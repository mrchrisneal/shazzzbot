import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def release_job():
    return yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())["jobs"]["image"]


def step(name):
    return next(item for item in release_job()["steps"] if item.get("name") == name)


def test_release_runs_the_ci_gate_before_the_image_job_and_github_runs_nothing_else():
    jobs = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())["jobs"]
    assert jobs["check"] == {"uses": "./.github/workflows/ci.yml"} and jobs["image"]["needs"] == "check"
    assert "actions" not in jobs["image"]["permissions"]
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    assert ci[True] == {"workflow_call": None}
    assert not (ROOT / ".github/dependabot.yml").exists()
    for path in (ROOT / ".github/workflows").glob("*.yml"):
        triggers = yaml.safe_load(path.read_text())[True]
        assert "pull_request" not in triggers and "pull_request_target" not in triggers, path.name


def test_release_checks_the_built_bot_and_helper_versions_before_publishing():
    body = next(item["run"] for item in release_job()["steps"] if item.get("name") == "Build and push")
    assert 'version="$(python3 -m tools.release_check version VERSION)"' in body
    assert "from shazzzbot import __version__" in body
    assert "--network none --entrypoint python" in body
    assert 'sys.path.insert(0, "dist/helper.pyz"); from helper import VERSION' in body
    validation = body.index(
        'python3 -m tools.release_check versions "$TAG" "$version" "$bot_version" "$helper_version"')
    assert body.index("docker build") < body.index("tools/build_helper.py") < validation
    assert validation < body.index("docker push") < body.index("tools.manifest build")
    assert "gh release" not in body.replace('gh release view "$TAG" >/dev/null', "")


def test_release_ci_only_drafts_and_never_publishes_or_moves_latest():
    workflow = (ROOT / ".github/workflows/release.yml").read_text()
    for forbidden in ("--draft=false", "--latest\n", ":latest", "gh release edit", "--generate-notes",
                      "releases/tags/", "--clobber"):
        assert forbidden not in workflow
    build = step("Build and push")["run"]
    refuse = build.index('if gh release view "$TAG" >/dev/null 2>&1; then')
    assert refuse < build.index("docker login") and "already exists" in build
    body = step("Draft release")["run"]
    assert 'python3 -m tools.release_check notes "$TAG" CHANGELOG.md > "$notes"' in body
    create = body.index('gh release create "$TAG" --verify-tag --draft --latest=false --notes-file "$notes"')
    upload = body.index('gh release upload "$TAG"')
    assets = body.index('python3 -m tools.release_check assets "$release_info" dist --draft')
    download = body.index('timeout 180 gh release download "$TAG" --dir "$downloads"')
    checksums = body.index('python3 -m tools.release_check downloads dist "$downloads" --draft')
    assert create < upload < assets < download < checksums


def test_release_pushes_only_the_staging_tag():
    build = step("Build and push")["run"]
    assert 'stage="$image:staging-$SHA"' in build
    assert [line.strip() for line in build.splitlines() if "docker push " in line] == ['docker push "$stage"']
    assert 'export RELEASE_IMAGE="$image:$TAG@${digest#*@}"' in build


def test_release_attests_the_image_digest_assets_and_checksum_list_with_pinned_actions():
    job = release_job()
    assert job["permissions"]["id-token"] == "write" and job["permissions"]["attestations"] == "write"
    names = [item.get("name") for item in job["steps"]]
    assert names[1:] == ["Install SBOM tool", "Build and push", "Attest image", "Attest release assets",
                         "Attest checksum list", "Draft release"]
    pinned = "actions/attest@1e69f48acb82d1966a394da916b4c1698aa569d6"
    image, assets, sums = step("Attest image"), step("Attest release assets"), step("Attest checksum list")
    assert image["uses"] == assets["uses"] == sums["uses"] == pinned
    assert image["with"] == {"subject-name": "${{ steps.build.outputs.image }}",
                             "subject-digest": "${{ steps.build.outputs.digest }}",
                             "push-to-registry": False, "create-storage-record": False}
    assert assets["with"] == {"subject-checksums": "dist/SHA256SUMS"}
    assert sums["with"] == {"subject-path": "dist/SHA256SUMS"}
    assert 'image=%s\\ndigest=%s\\n' in step("Build and push")["run"]


def test_github_ci_runs_the_full_root_container_gate_before_node_checks():
    job = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]["check"]
    assert job["timeout-minutes"] == 60
    body = next(item["run"] for item in job["steps"] if item.get("name") == "Tests with a coverage report")
    assert './test.sh --cov --cov-report=term' in body
    assert 'python -m pytest' not in body
    assert body.index('./test.sh') < body.index('node docs/demo/loader-test.mjs')


def test_release_publishes_the_pinned_platform_bundle_with_all_integrity_assets():
    steps = release_job()["steps"]
    names = [item.get("name") for item in steps]
    assert names.index("Install SBOM tool") < names.index("Build and push")
    install = step("Install SBOM tool")["run"]
    assert re.search(r"trivy_sha256='[0-9a-f]{64}'", install)
    assert re.search(r"https://github\.com/aquasecurity/trivy/releases/download/v[0-9.]+/\S+\.tar\.gz", install)
    assert install.index('printf \'%s  %s\\n\' "$trivy_sha256" "$archive" | sha256sum --check --strict --status') \
        < install.index('tar -xzf "$archive" -C "$tools" trivy')
    body = step("Build and push")["run"]
    assert 'tools/build_helper.py --bundle-dir dist --version "$TAG" --revision "$SHA"' in body
    assert '--helper-dir dist --install-dir .' in body and '--out dist/files.json' in body
    assert 'Path("dist/helper-unraid.json").read_bytes()' in body
    assert body.index('image_id="$(docker image inspect') \
        < body.index('image --image-src docker --format cyclonedx') \
        < body.index("release_check sbom dist/runtime.cdx.json") \
        < body.index('== "$image_id"') < body.index('docker push "$stage"')
    checksums = body.split("sha256sum ", 1)[1].split(" > SHA256SUMS", 1)[0].replace("\\\n", " ").split()
    assert checksums == ["source.tar.gz", "helper.pyz", "helper-unraid.json",
                         "shazzzbot-helper-unraid.py", "release.json", "files.json", "runtime.cdx.json", "shazzzbot.sh"]
    assert body.index("cp -- shazzzbot.sh dist/") < body.index("sha256sum ")
    assert body.index("tools.manifest build") < body.index("sha256sum ")
    assert step("Attest release assets")["with"]["subject-checksums"] == "dist/SHA256SUMS"
    draft = step("Draft release")["run"]
    publish = draft.split('gh release upload "$TAG" ', 1)[1].split("\ntimeout", 1)[0]
    assert set(publish.replace("\\\n", " ").split()) == {"dist/" + name for name in (*checksums, "SHA256SUMS")}


def test_local_image_builds_refresh_os_packages_at_least_daily():
    docker = (ROOT / "Dockerfile").read_text()
    stages, = [re.split(r"^FROM ", docker, flags=re.MULTILINE)[1:]]
    assert len(stages) == 2 and " AS preview" in stages[0].splitlines()[0]
    assert "ARG OS_REFRESH" not in stages[0]
    final = stages[1]
    assert final.index("ARG OS_REFRESH") < final.index("apt-get upgrade") < final.index("pip install")
    refresh = '--build-arg OS_REFRESH="$(date -u +%F)"'
    assert refresh in (ROOT / "tools/setup_deploy.sh").read_text()


def test_release_source_archive_is_gated_on_setup_limits_before_anything_is_pushed():
    from tools import setup_artifacts

    release = (ROOT / ".github/workflows/release.yml").read_text()
    archive = 'git archive --format=tar --prefix=shazzzbot/ "$SHA" | gzip -n > dist/source.tar.gz'
    assert release.index(archive) < release.index("release_check source dist/source.tar.gz") \
        < release.index('docker push "$stage"')
    setup = (ROOT / "tools/setup_source.sh").read_text()
    assert re.search(rf"--max-filesize {setup_artifacts.MAX_DOWNLOAD} -o \"\$TMPF/source\.tar\.gz\"", setup)


def test_demo_data_stays_out_of_every_git_archive():
    lines = (ROOT / ".gitattributes").read_text().splitlines()
    assert lines == ["docs/demo/frames/** export-ignore", "docs/demo/frames.json export-ignore",
                     "docs/demo/snapshots.json export-ignore"]
