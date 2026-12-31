"""The commands around the catalogue: split, content checksums, assemble."""

from __future__ import annotations

import hashlib
import http.client
import json
import time

import pytest

import archive
import assemble
import catalogue
import fill_content_checksums
import sample
import split_manifest
from conftest import write_archive


def write_published(folder):
    """The sample manifest and outlines as files, as a release holds them."""
    folder.mkdir(parents=True, exist_ok=True)
    outlines = json.dumps(sample.outlines(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    manifest = sample.manifest()
    manifest["outlines"].update(size=len(outlines), sha256=hashlib.sha256(outlines).hexdigest())
    (folder / "outlines-r7.geojson").write_bytes(outlines)
    (folder / "manifest.json").write_bytes(json.dumps(manifest, ensure_ascii=False).encode("utf-8"))
    return folder / "manifest.json", folder / "outlines-r7.geojson"


class TestSplitCommand:
    def test_it_writes_the_catalogue_and_reports_the_round_trip(self, tmp_path, capsys):
        manifest, outlines = write_published(tmp_path / "live")
        root = tmp_path / "catalogue"
        code = split_manifest.run(["--manifest", str(manifest), "--outlines", str(outlines), "--catalogue", str(root)])
        out = capsys.readouterr().out
        assert code == 0
        assert "3 lakes" in out and "nothing lost or changed" in out
        assert sorted(catalogue.load(root).waters) == ["ch-aegerisee", "ch-rotsee", "no-zzz-vatnet"]

    def test_an_outlines_file_that_is_not_the_manifests_is_refused(self, tmp_path, capsys):
        manifest, outlines = write_published(tmp_path / "live")
        outlines.write_bytes(outlines.read_bytes() + b" ")
        root = tmp_path / "catalogue"
        code = split_manifest.run(["--manifest", str(manifest), "--outlines", str(outlines), "--catalogue", str(root)])
        assert code == 1
        assert "checksum" in capsys.readouterr().out
        assert not root.exists()


    @pytest.mark.parametrize("content", [None, b"<html>", b"[]", b"{}", b"\xff"])
    def test_a_manifest_that_cannot_be_used_is_explained(self, tmp_path, capsys, content):
        manifest = tmp_path / "manifest.json"
        if content is not None:
            manifest.write_bytes(content)
        assert split_manifest.run(["--compare", "--manifest", str(manifest)]) == 1
        assert "manifest.json" in capsys.readouterr().out

    @pytest.mark.parametrize("content", [None, b"<html>", b"[]", b'{"features": [5]}'])
    def test_an_outlines_file_that_cannot_be_used_is_explained(self, tmp_path, capsys, content):
        manifest, outlines = write_published(tmp_path / "live")
        if content is None:
            outlines.unlink()
        else:
            outlines.write_bytes(content)
            stated = json.loads(manifest.read_text("utf-8"))
            stated["outlines"]["sha256"] = hashlib.sha256(content).hexdigest()
            manifest.write_text(json.dumps(stated), "utf-8")
        assert split_manifest.run(["--compare", "--manifest", str(manifest), "--outlines", str(outlines)]) == 1
        assert "outlines-r7.geojson" in capsys.readouterr().out


class TestCompareWithPublished:
    def split(self, tmp_path):
        manifest, outlines = write_published(tmp_path / "live")
        root = tmp_path / "catalogue"
        args = ["--manifest", str(manifest), "--outlines", str(outlines), "--catalogue", str(root)]
        assert split_manifest.run(args) == 0
        return root, manifest, args

    def test_an_untouched_catalogue_reproduces_the_published_manifest_to_the_byte(self, tmp_path, capsys):
        root, manifest, args = self.split(tmp_path)
        before = sorted(p.read_bytes() for p in (root / "waters").iterdir())
        capsys.readouterr()
        assert split_manifest.run([*args, "--compare"]) == 0
        out = capsys.readouterr().out
        assert "same content" in out and "byte for byte" in out
        assert sorted(p.read_bytes() for p in (root / "waters").iterdir()) == before, "comparing writes nothing"

    def test_content_checksums_in_the_catalogue_do_not_count_as_a_difference(self, tmp_path):
        root, _, args = self.split(tmp_path)
        cat = catalogue.load(root)
        cat.waters["ch-rotsee"]["contentSha256"] = "e" * 64
        catalogue.write_water(root, cat.waters["ch-rotsee"])
        assert split_manifest.run([*args, "--compare"]) == 0

    def test_a_lake_published_since_the_split_is_noticed(self, tmp_path, capsys):
        root, manifest, args = self.split(tmp_path)
        published = json.loads(manifest.read_text("utf-8"))
        extra = dict(published["waters"][0], id="no-new-lake")
        published["waters"].append(extra)
        manifest.write_text(json.dumps(published, ensure_ascii=False), "utf-8")
        capsys.readouterr()
        assert split_manifest.run([*args, "--compare"]) == 1
        assert "no-new-lake: in the manifest, not in the catalogue" in capsys.readouterr().out

    def test_a_changed_lake_is_noticed(self, tmp_path, capsys):
        root, _, args = self.split(tmp_path)
        cat = catalogue.load(root)
        cat.waters["ch-rotsee"]["waterLevelM"] = 1.5
        catalogue.write_water(root, cat.waters["ch-rotsee"])
        capsys.readouterr()
        assert split_manifest.run([*args, "--compare"]) == 1
        assert "ch-rotsee: the entry differs in waterLevelM" in capsys.readouterr().out

    def test_an_expected_difference_does_not_hide_another_one(self, tmp_path, capsys):
        root, _, args = self.split(tmp_path)
        cat = catalogue.load(root)
        cat.waters["ch-rotsee"].update(countries=["CH", "DE"])
        catalogue.write_water(root, cat.waters["ch-rotsee"])
        capsys.readouterr()
        assert split_manifest.run([*args, "--compare"]) == 1
        assert "ch-rotsee: the entry differs in countries\n" in capsys.readouterr().out
        cat.waters["ch-rotsee"].update(waterLevelM=1.5)
        catalogue.write_water(root, cat.waters["ch-rotsee"])
        assert split_manifest.run([*args, "--compare"]) == 1
        assert "ch-rotsee: the entry differs in countries, waterLevelM\n" in capsys.readouterr().out


def archive_for(tmp_path, name: str, tiles: dict[int, bytes]):
    path = write_archive(tmp_path / name, tiles)
    archive.normalise_gzip_headers(path)
    return path


@pytest.fixture
def published(tmp_path):
    """A catalogue whose three lakes point at real little archives, and a
    stand-in for the download that copies them."""
    root = tmp_path / "catalogue"
    cat = sample.split_into(root)
    files = {}
    for number, (water_id, entry) in enumerate(sorted(cat.waters.items())):
        path = archive_for(tmp_path, f"{water_id}.pmtiles", {5: b"five", 6 + number: b"other"})
        entry["asset"].update(size=path.stat().st_size, sha256=archive.sha256_of(path))
        catalogue.write_water(root, entry)
        files[entry["asset"]["url"]] = path

    def fetch(url, target):
        target.write_bytes(files[url].read_bytes())

    return root, files, fetch


class TestFillContentChecksums:
    def test_every_lake_gets_its_checksum(self, published):
        root, files, fetch = published
        done, failed = fill_content_checksums.fill(root, fetch=fetch, jobs=2)
        assert (sorted(done), failed) == (["ch-aegerisee", "ch-rotsee", "no-zzz-vatnet"], {})
        cat = catalogue.load(root)
        for entry in cat.waters.values():
            assert entry["contentSha256"] == archive.content_sha256(files[entry["asset"]["url"]])
            assert list(entry)[-1] == "contentSha256"

    def test_a_lake_that_has_one_is_left_alone(self, published):
        root, _, fetch = published
        cat = catalogue.load(root)
        cat.waters["ch-rotsee"]["contentSha256"] = "f" * 64
        catalogue.write_water(root, cat.waters["ch-rotsee"])
        done, _ = fill_content_checksums.fill(root, fetch=fetch)
        assert "ch-rotsee" not in done
        assert catalogue.load(root).waters["ch-rotsee"]["contentSha256"] == "f" * 64

    def test_named_lakes_are_computed_again(self, published):
        root, files, fetch = published
        cat = catalogue.load(root)
        cat.waters["ch-rotsee"]["contentSha256"] = "f" * 64
        catalogue.write_water(root, cat.waters["ch-rotsee"])
        done, _ = fill_content_checksums.fill(root, ids=["ch-rotsee"], fetch=fetch)
        assert done == ["ch-rotsee"]
        assert catalogue.load(root).waters["ch-rotsee"]["contentSha256"] != "f" * 64
        assert "contentSha256" not in catalogue.load(root).waters["ch-aegerisee"]

    def test_a_download_with_the_wrong_checksum_is_not_trusted(self, published):
        root, files, fetch = published
        url = catalogue.load(root).waters["ch-rotsee"]["asset"]["url"]
        files[url] = archive_for(files[url].parent, "other.pmtiles", {1: b"not the published bytes"})
        done, failed = fill_content_checksums.fill(root, fetch=fetch)
        assert "ch-rotsee" not in done
        assert "sha256" in failed["ch-rotsee"] or "size" in failed["ch-rotsee"]
        assert "contentSha256" not in catalogue.load(root).waters["ch-rotsee"]

    def test_a_failed_download_is_reported_and_the_rest_goes_on(self, published):
        root, _, fetch = published

        def flaky(url, target):
            if "ch-rotsee" in url:
                raise OSError("connection reset")
            fetch(url, target)

        done, failed = fill_content_checksums.fill(root, fetch=flaky, attempts=2)
        assert sorted(done) == ["ch-aegerisee", "no-zzz-vatnet"]
        assert "connection reset" in failed["ch-rotsee"]

    def test_a_damaged_archive_is_reported_and_the_rest_goes_on(self, published):
        import gzip

        root, files, fetch = published
        entry = catalogue.load(root).waters["ch-rotsee"]
        path = files[entry["asset"]["url"]]
        offset = archive.gzip_stream_offsets(path)[0]
        with path.open("r+b") as f:  # a directory that ends early
            f.seek(offset)
            f.write(gzip.compress(b"\x05\x01")[:20])
        entry["asset"].update(size=path.stat().st_size, sha256=archive.sha256_of(path))
        catalogue.write_water(root, entry)
        done, failed = fill_content_checksums.fill(root, fetch=fetch)
        assert sorted(done) == ["ch-aegerisee", "no-zzz-vatnet"]
        assert "ch-rotsee" in failed

    def test_a_broken_http_answer_is_tried_again(self, published):
        root, _, fetch = published
        asked = []

        def flaky(url, target):
            asked.append(url)
            if len(asked) == 1:
                raise http.client.BadStatusLine("garbage")
            fetch(url, target)

        assert fill_content_checksums.fill(root, ids=["ch-rotsee"], fetch=flaky) == (["ch-rotsee"], {})
        assert len(asked) == 2

    def test_a_server_that_never_answers_properly_does_not_end_the_run(self, published):
        root, _, fetch = published

        def broken(url, target):
            if "ch-rotsee" in url:
                raise http.client.BadStatusLine("garbage")
            fetch(url, target)

        done, failed = fill_content_checksums.fill(root, fetch=broken)
        assert sorted(done) == ["ch-aegerisee", "no-zzz-vatnet"]
        assert "download failed" in failed["ch-rotsee"]

    def test_a_download_that_ends_early_is_tried_again(self, published):
        root, _, fetch = published
        asked = []

        def cut(url, target):
            asked.append(url)
            fetch(url, target)
            if len(asked) == 1:
                target.write_bytes(target.read_bytes()[:3])

        assert fill_content_checksums.fill(root, ids=["ch-rotsee"], fetch=cut) == (["ch-rotsee"], {})
        assert len(asked) == 2

    def test_a_download_that_is_too_long_is_not_tried_again(self, published):
        root, _, fetch = published
        asked = []

        def longer(url, target):
            asked.append(url)
            fetch(url, target)
            target.write_bytes(target.read_bytes() + b"x")

        _, failed = fill_content_checksums.fill(root, ids=["ch-rotsee"], fetch=longer)
        assert "size is" in failed["ch-rotsee"] and len(asked) == 1

    def test_a_lake_named_twice_is_fetched_once(self, published):
        root, _, fetch = published
        asked = []

        def counted(url, target):
            asked.append(url)
            fetch(url, target)

        assert fill_content_checksums.fill(root, ids=["ch-rotsee", "ch-rotsee"], fetch=counted) == (["ch-rotsee"], {})
        assert len(asked) == 1

    def test_a_copied_file_with_the_old_id_never_overwrites_the_other_lake(self, published):
        root, _, fetch = published
        before = (root / "waters" / "ch-rotsee.json").read_bytes()
        (root / "waters" / "ch-new.json").write_bytes((root / "waters" / "ch-aegerisee.json").read_bytes().replace(b"ch-aegerisee", b"ch-rotsee"))
        with pytest.raises(catalogue.CatalogueError, match="ch-new"):
            fill_content_checksums.fill(root, fetch=fetch)
        assert (root / "waters" / "ch-rotsee.json").read_bytes() == before

    @pytest.mark.parametrize("asset", [None, "ch-rotsee-r3.pmtiles", {"url": "x"}])
    def test_a_lake_without_an_archive_is_reported_and_the_rest_goes_on(self, published, asset):
        root, _, fetch = published
        entry = catalogue.load(root).waters["ch-rotsee"]
        entry["asset"] = asset
        catalogue.write_water(root, entry)
        done, failed = fill_content_checksums.fill(root, fetch=fetch)
        assert sorted(done) == ["ch-aegerisee", "no-zzz-vatnet"]
        assert "asset" in failed["ch-rotsee"]

    @pytest.mark.parametrize("empty", [None, ""])
    def test_an_empty_checksum_counts_as_missing(self, published, empty):
        root, _, fetch = published
        entry = catalogue.load(root).waters["ch-rotsee"]
        entry["contentSha256"] = empty
        catalogue.write_water(root, entry)
        done, _ = fill_content_checksums.fill(root, fetch=fetch)
        assert "ch-rotsee" in done

    def test_stopping_the_run_drops_the_downloads_that_wait(self, published):
        root, _, fetch = published
        entry = catalogue.load(root).waters["ch-rotsee"]
        for number in range(30):
            catalogue.write_water(root, {**entry, "id": f"ch-n{number}"})
        asked = []

        def slow(url, target):
            asked.append(url)
            time.sleep(0.02)
            fetch(url, target)

        def stop(line):
            raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            fill_content_checksums.fill(root, fetch=slow, jobs=2, report=stop)
        assert len(asked) < 15

    def test_an_unknown_lake_is_an_error(self, published):
        root, _, fetch = published
        with pytest.raises(catalogue.CatalogueError, match="no-such"):
            fill_content_checksums.fill(root, ids=["no-such"], fetch=fetch)


class TestAssembleCommand:
    def test_it_writes_the_release_files(self, tmp_path, capsys):
        root = tmp_path / "catalogue"
        sample.checked_into(root)
        out = tmp_path / "out"
        code = assemble.run(["--release", "2026.12.28", "--catalogue", str(root), "--out", str(out)])
        assert code == 0
        manifest = json.loads((out / "manifest.json").read_text("utf-8"))
        outlines = (out / "outlines.geojson").read_bytes()
        assert manifest["schemaVersion"] == 1 and manifest["release"] == "2026.12.28"
        assert manifest["outlines"]["sha256"] == hashlib.sha256(outlines).hexdigest()
        assert sorted(p.name for p in out.iterdir()) == ["manifest.json", "outlines.geojson"]
        assert "3 lakes" in capsys.readouterr().out

    def test_the_schema_0_form_goes_to_its_own_folder(self, tmp_path):
        root = tmp_path / "catalogue"
        sample.checked_into(root)
        out, mirror = tmp_path / "out", tmp_path / "mirror"
        assert assemble.run(["--release", "2026.12.28", "--catalogue", str(root), "--out", str(out), "--schema0-out", str(mirror)]) == 0
        v1 = json.loads((out / "manifest.json").read_text("utf-8"))
        v0 = json.loads((mirror / "manifest.json").read_text("utf-8"))
        assert v0["schemaVersion"] == 0 and v0["prototype"] is True
        assert v0["waters"] == v1["waters"] and v0["outlines"] == v1["outlines"]

    def test_a_catalogue_with_problems_is_not_assembled(self, tmp_path, capsys):
        root = tmp_path / "catalogue"
        cat = sample.checked_into(root)
        cat.waters["ch-rotsee"]["bbox"] = [9.0, 47.0, 8.0, 48.0]
        catalogue.write_water(root, cat.waters["ch-rotsee"])
        out = tmp_path / "out"
        assert assemble.run(["--release", "2026.12.28", "--catalogue", str(root), "--out", str(out)]) == 1
        assert "ch-rotsee" in capsys.readouterr().out
        assert not out.exists()
