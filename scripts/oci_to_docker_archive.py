#!/usr/bin/env python3
"""Convert a verified single-platform OCI image archive to Docker-loadable archive."""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import pathlib
import re
import shutil
import tarfile
import tempfile
from typing import Any

MAX_LAYER_UNCOMPRESSED_BYTES = 512_000_000
MAX_TOTAL_UNCOMPRESSED_BYTES = 1_000_000_000


def _digest_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _blob_member(archive: tarfile.TarFile, digest: str) -> tarfile.TarInfo:
    algorithm, separator, value = digest.partition(":")
    if not separator or algorithm != "sha256" or len(value) != 64:
        raise ValueError("oci_digest_invalid")
    member = archive.getmember(f"blobs/sha256/{value}")
    if not member.isfile():
        raise ValueError("oci_blob_not_regular_file")
    return member


def _read_blob(archive: tarfile.TarFile, digest: str, limit: int = 8_000_000) -> bytes:
    member = _blob_member(archive, digest)
    if member.size > limit:
        raise ValueError("oci_metadata_blob_too_large")
    source = archive.extractfile(member)
    if source is None:
        raise ValueError("oci_blob_unreadable")
    data = source.read(limit + 1)
    if len(data) != member.size or _digest_bytes(data) != digest:
        raise ValueError("oci_blob_digest_mismatch")
    return data


def _verify_all_oci_blobs(archive: tarfile.TarFile) -> None:
    seen = set()
    for member in archive.getmembers():
        if member.name.startswith("/") or ".." in pathlib.PurePosixPath(member.name).parts:
            raise ValueError("oci_archive_unsafe_path")
        if not (member.isfile() or member.isdir()):
            raise ValueError("oci_archive_special_file_rejected")
        if not member.isfile() or not member.name.startswith("blobs/sha256/"):
            continue
        name = member.name.rsplit("/", 1)[-1]
        if len(name) != 64 or any(char not in "0123456789abcdef" for char in name) or name in seen:
            raise ValueError("oci_blob_name_invalid_or_duplicate")
        seen.add(name)
        source = archive.extractfile(member)
        if source is None:
            raise ValueError("oci_blob_unreadable")
        digest = hashlib.sha256()
        size = 0
        while True:
            chunk = source.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            digest.update(chunk)
        if size != member.size or digest.hexdigest() != name:
            raise ValueError("oci_blob_digest_mismatch")


def _find_linux_amd64_manifests(
    archive: tarfile.TarFile,
    descriptors: list[dict[str, Any]],
    *,
    depth: int = 0,
) -> list[dict[str, Any]]:
    """Resolve runnable linux/amd64 image manifests, excluding BuildKit attestations.

    OCI exporters may put nested indexes in the layout index, and some exporters
    omit the descriptor platform even though the referenced image config carries
    the authoritative os/architecture. Attestation manifests are deliberately
    not runnable images and must never be selected.
    """
    if depth > 8:
        raise ValueError("oci_index_nesting_limit_exceeded")

    matches: list[dict[str, Any]] = []
    for descriptor in descriptors:
        if not isinstance(descriptor, dict):
            raise ValueError("oci_index_descriptor_invalid")

        annotations = descriptor.get("annotations") or {}
        if not isinstance(annotations, dict):
            raise ValueError("oci_descriptor_annotations_invalid")
        if annotations.get("vnd.docker.reference.type") == "attestation-manifest":
            continue
        if descriptor.get("artifactType"):
            continue

        media_type = descriptor.get("mediaType", "")
        digest = descriptor.get("digest")
        if not isinstance(digest, str):
            raise ValueError("oci_index_descriptor_digest_missing")

        if media_type == "application/vnd.oci.image.index.v1+json":
            nested = json.loads(_read_blob(archive, digest))
            if nested.get("schemaVersion") != 2 or not isinstance(nested.get("manifests"), list):
                raise ValueError("oci_nested_index_schema_invalid")
            matches.extend(_find_linux_amd64_manifests(
                archive, nested["manifests"], depth=depth + 1
            ))
            continue

        if media_type not in {
            "application/vnd.oci.image.manifest.v1+json",
            "application/vnd.docker.distribution.manifest.v2+json",
        }:
            # Unknown/auxiliary descriptor types are not runnable image manifests.
            continue

        manifest = json.loads(_read_blob(archive, digest))
        if manifest.get("artifactType") or manifest.get("subject"):
            continue

        platform = descriptor.get("platform")
        if isinstance(platform, dict):
            os_name = platform.get("os")
            architecture = platform.get("architecture")
            if os_name in (None, "", "unknown") or architecture in (None, "", "unknown"):
                continue
        else:
            # OCI descriptor platform is optional. Resolve it from the image config
            # rather than rejecting a valid single-platform image.
            config_descriptor = manifest.get("config")
            if not isinstance(config_descriptor, dict) or not isinstance(config_descriptor.get("digest"), str):
                continue
            config = json.loads(_read_blob(archive, config_descriptor["digest"]))
            os_name = config.get("os")
            architecture = config.get("architecture")

        if os_name == "linux" and architecture == "amd64":
            matches.append(descriptor)

    return matches


def convert(oci_archive: pathlib.Path, docker_archive: pathlib.Path, repo_tag: str) -> dict[str, Any]:
    repository, separator, tag = repo_tag.rpartition(":")
    repository_pattern = r"[a-z0-9]+(?:[._-][a-z0-9]+)*(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*"
    tag_pattern = r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}"
    if not separator or not re.fullmatch(repository_pattern, repository) or not re.fullmatch(tag_pattern, tag):
        raise ValueError("docker_repo_tag_invalid")
    with tarfile.open(oci_archive, "r:*") as source:
        _verify_all_oci_blobs(source)
        index_member = source.getmember("index.json")
        if not index_member.isfile() or index_member.size > 2_000_000:
            raise ValueError("oci_index_invalid")
        index_source = source.extractfile(index_member)
        if index_source is None:
            raise ValueError("oci_index_unreadable")
        index = json.loads(index_source.read())
        if index.get("schemaVersion") != 2 or not isinstance(index.get("manifests"), list):
            raise ValueError("oci_index_schema_invalid")
        candidates = _find_linux_amd64_manifests(source, index["manifests"])
        if len(candidates) != 1:
            summaries = [
                {
                    "media_type": item.get("mediaType"),
                    "platform": item.get("platform"),
                    "attestation": (item.get("annotations") or {}).get("vnd.docker.reference.type") == "attestation-manifest",
                }
                for item in index["manifests"] if isinstance(item, dict)
            ]
            raise ValueError(
                "oci_expected_one_linux_amd64_manifest: "
                f"found {len(candidates)}; top_level_descriptors={summaries}"
            )
        image_descriptor = candidates[0]
        image_manifest = json.loads(_read_blob(source, image_descriptor["digest"]))
        if image_manifest.get("schemaVersion") != 2:
            raise ValueError("oci_image_manifest_schema_invalid")
        config_descriptor = image_manifest.get("config")
        layers = image_manifest.get("layers")
        if not isinstance(config_descriptor, dict) or not isinstance(layers, list) or not layers:
            raise ValueError("oci_image_manifest_incomplete")
        config_bytes = _read_blob(source, config_descriptor["digest"])
        config = json.loads(config_bytes)
        diff_ids = ((config.get("rootfs") or {}).get("diff_ids"))
        if not isinstance(diff_ids, list) or len(diff_ids) != len(layers):
            raise ValueError("oci_layer_diff_id_count_mismatch")
        if len(layers) > 64:
            raise ValueError("oci_layer_count_out_of_bounds")
        config_digest = config_descriptor["digest"].split(":", 1)[1]
        config_name = config_digest + ".json"
        docker_layers = []
        chain_ids = []
        previous_chain = None
        total_uncompressed_bytes = 0
        with tempfile.TemporaryDirectory(prefix="opencode-oci-convert-") as temporary:
            temp = pathlib.Path(temporary)
            for index, (descriptor, diff_id) in enumerate(zip(layers, diff_ids)):
                if not isinstance(descriptor, dict) or not isinstance(diff_id, str):
                    raise ValueError("oci_layer_descriptor_invalid")
                media_type = descriptor.get("mediaType", "")
                if media_type not in {
                    "application/vnd.oci.image.layer.v1.tar+gzip",
                    "application/vnd.oci.image.layer.v1.tar",
                    "application/vnd.docker.image.rootfs.diff.tar.gzip",
                    "application/vnd.docker.image.rootfs.diff.tar",
                }:
                    raise ValueError("oci_layer_media_type_unsupported")
                member = _blob_member(source, descriptor["digest"])
                compressed = source.extractfile(member)
                if compressed is None:
                    raise ValueError("oci_layer_unreadable")
                output = temp / f"layer-{index}.tar"
                digest = hashlib.sha256()
                byte_count = 0
                if media_type.endswith("+gzip") or media_type.endswith(".gzip"):
                    reader = gzip.GzipFile(fileobj=compressed, mode="rb")
                else:
                    reader = compressed
                with reader, output.open("xb") as target:
                    while True:
                        chunk = reader.read(1024 * 1024)
                        if not chunk:
                            break
                        byte_count += len(chunk)
                        total_uncompressed_bytes += len(chunk)
                        if byte_count > MAX_LAYER_UNCOMPRESSED_BYTES or total_uncompressed_bytes > MAX_TOTAL_UNCOMPRESSED_BYTES:
                            raise ValueError("oci_uncompressed_layer_size_limit_exceeded")
                        digest.update(chunk)
                        target.write(chunk)
                if _digest_bytes_from_hex(digest.hexdigest()) != diff_id:
                    raise ValueError("oci_uncompressed_layer_digest_mismatch")
                chain = diff_id if previous_chain is None else _digest_bytes((previous_chain + " " + diff_id).encode())
                chain_hex = chain.split(":", 1)[1]
                layer_dir = temp / chain_hex
                layer_dir.mkdir()
                shutil.copyfile(output, layer_dir / "layer.tar")
                (layer_dir / "VERSION").write_text("1.0", encoding="utf-8")
                metadata = {"id": chain, "created": (config.get("created") or "1970-01-01T00:00:00Z")}
                if previous_chain is not None:
                    metadata["parent"] = previous_chain
                (layer_dir / "json").write_text(json.dumps(metadata, separators=(",", ":")), encoding="utf-8")
                docker_layers.append(f"{chain_hex}/layer.tar")
                chain_ids.append(chain)
                previous_chain = chain
            manifest = [{
                "Config": config_name,
                "RepoTags": [repo_tag],
                "Layers": docker_layers,
            }]
            repositories = {repo_tag.rsplit(":", 1)[0]: {repo_tag.rsplit(":", 1)[1]: chain_ids[-1].split(":", 1)[1]}}
            docker_archive.parent.mkdir(parents=True, exist_ok=True)
            with tarfile.open(docker_archive, "w:gz") as output_tar:
                config_file = temp / config_name
                config_file.write_bytes(config_bytes)
                output_tar.add(config_file, arcname=config_name)
                manifest_file = temp / "manifest.json"
                manifest_file.write_text(json.dumps(manifest, separators=(",", ":")), encoding="utf-8")
                output_tar.add(manifest_file, arcname="manifest.json")
                repositories_file = temp / "repositories"
                repositories_file.write_text(json.dumps(repositories, separators=(",", ":")), encoding="utf-8")
                output_tar.add(repositories_file, arcname="repositories")
                for index, chain in enumerate(chain_ids):
                    layer_dir = temp / chain.split(":", 1)[1]
                    for name in ("VERSION", "json", "layer.tar"):
                        output_tar.add(layer_dir / name, arcname=f"{layer_dir.name}/{name}")
        return {
            "repo_tag": repo_tag,
            "config_digest": "sha256:" + config_digest,
            "layer_count": len(layers),
            "uncompressed_layer_bytes": total_uncompressed_bytes,
        }


def _digest_bytes_from_hex(value: str) -> str:
    return "sha256:" + value


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("oci_archive", type=pathlib.Path)
    parser.add_argument("docker_archive", type=pathlib.Path)
    parser.add_argument("--tag", default="openfooty-opencode-eval:v2.5.1")
    args = parser.parse_args()
    result = convert(args.oci_archive, args.docker_archive, args.tag)
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
