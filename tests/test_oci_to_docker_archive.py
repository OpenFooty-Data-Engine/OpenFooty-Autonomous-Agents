import gzip
import hashlib
import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path

from scripts.oci_to_docker_archive import convert


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def tar_bytes(filename, payload):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w") as archive:
        info = tarfile.TarInfo(filename)
        info.size = len(payload)
        archive.addfile(info, io.BytesIO(payload))
    return output.getvalue()


def add_member(archive, name, payload):
    info = tarfile.TarInfo(name)
    info.size = len(payload)
    archive.addfile(info, io.BytesIO(payload))


def make_oci_archive(path, *, corrupt_blob=False, platform=("linux", "amd64"), include_attestation=False):
    layer = tar_bytes("synthetic.txt", b"hello openfooty")
    compressed_layer = gzip.compress(layer, mtime=0)
    config = json.dumps({
        "architecture": "amd64",
        "os": "linux",
        "created": "2026-12-10T00:00:00Z",
        "rootfs": {"type": "layers", "diff_ids": [digest(layer)]},
    }, separators=(",", ":")).encode()
    config_digest = digest(config)
    layer_digest = digest(compressed_layer)
    manifest = json.dumps({
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": {
            "mediaType": "application/vnd.oci.image.config.v1+json",
            "digest": config_digest,
            "size": len(config),
        },
        "layers": [{
            "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
            "digest": layer_digest,
            "size": len(compressed_layer),
        }],
    }, separators=(",", ":")).encode()
    manifest_digest = digest(manifest)
    image_descriptor = {
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "digest": manifest_digest,
        "size": len(manifest),
    }
    if platform is not None:
        image_descriptor["platform"] = {"os": platform[0], "architecture": platform[1]}
    descriptors = [image_descriptor]
    blobs = {
        "blobs/sha256/" + config_digest.split(":")[1]: config,
        "blobs/sha256/" + layer_digest.split(":")[1]: compressed_layer,
        "blobs/sha256/" + manifest_digest.split(":")[1]: manifest,
    }
    if include_attestation:
        # BuildKit attestation descriptors are not runnable images.
        attestation = b"{}"
        attestation_digest = digest(attestation)
        descriptors.append({
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "digest": attestation_digest,
            "size": len(attestation),
            "platform": {"os": "unknown", "architecture": "unknown"},
            "annotations": {
                "vnd.docker.reference.type": "attestation-manifest",
                "vnd.docker.reference.digest": manifest_digest,
            },
        })
        blobs["blobs/sha256/" + attestation_digest.split(":")[1]] = attestation
    index = json.dumps({
        "schemaVersion": 2,
        "manifests": descriptors,
    }, separators=(",", ":")).encode()
    with tarfile.open(path, "w") as archive:
        add_member(archive, "index.json", index)
        for name, content in blobs.items():
            if corrupt_blob and name.endswith(layer_digest.split(":")[1]):
                content = content + b"tampered"
            add_member(archive, name, content)


class OciToDockerArchiveTests(unittest.TestCase):
    def test_converts_verified_linux_amd64_oci_archive(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "image.oci.tar"
            output = Path(directory) / "image.docker.tar"
            make_oci_archive(source)
            result = convert(source, output, "openfooty-opencode-eval:v2.5.1")
            self.assertEqual(result["repo_tag"], "openfooty-opencode-eval:v2.5.1")
            self.assertEqual(result["layer_count"], 1)
            self.assertGreater(result["uncompressed_layer_bytes"], 0)
            with tarfile.open(output, "r:gz") as archive:
                manifest = json.loads(archive.extractfile("manifest.json").read())
                self.assertEqual(manifest[0]["RepoTags"], ["openfooty-opencode-eval:v2.5.1"])
                layer_name = manifest[0]["Layers"][0]
                self.assertEqual(archive.extractfile(layer_name).read(), tar_bytes("synthetic.txt", b"hello openfooty"))

    def test_rejects_corrupt_oci_blob_digest(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "corrupt.oci.tar"
            output = Path(directory) / "image.docker.tar"
            make_oci_archive(source, corrupt_blob=True)
            with self.assertRaisesRegex(ValueError, "oci_blob_digest_mismatch"):
                convert(source, output, "openfooty-opencode-eval:v2.5.1")

    def test_rejects_non_amd64_platform(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "arm.oci.tar"
            output = Path(directory) / "image.docker.tar"
            make_oci_archive(source, platform=("linux", "arm64"))
            with self.assertRaisesRegex(ValueError, "oci_expected_one_linux_amd64_manifest"):
                convert(source, output, "openfooty-opencode-eval:v2.5.1")

    def test_resolves_missing_platform_from_image_config_and_skips_buildkit_attestation(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "image.oci.tar"
            output = Path(directory) / "image.docker.tar"
            make_oci_archive(source, platform=None, include_attestation=True)
            result = convert(source, output, "openfooty-opencode-eval:v2.5.1")
            self.assertEqual(result["layer_count"], 1)
            self.assertTrue(output.is_file())
    def test_rejects_invalid_docker_tag(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "image.oci.tar"
            output = Path(directory) / "image.docker.tar"
            make_oci_archive(source)
            with self.assertRaisesRegex(ValueError, "docker_repo_tag_invalid"):
                convert(source, output, "not-a-valid-tag")


if __name__ == "__main__":
    unittest.main()
