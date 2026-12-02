"""Exercise the checked-in Actions contract with fake Git and Docker responses."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/build.yml"
REGISTRY = "ghcr.io/chronoaiproject"
UPSTREAM = "the-omega-institute/mathesis"
COMMIT = "abc1234"
LEAN_FILES = ("lean-toolchain", "lakefile.toml")
LEAN_INPUTS = (b"leanprover/lean4:v4.30.0\n", b'[package]\nname = "verifier"\n')
DIGEST = "sha256:" + "a" * 64

MOCK_GIT = """#!/bin/sh
set -eu
test "$#" = 3
test "$1" = rev-parse
test "$2" = --short=7
test "$3" = HEAD
printf '%s\\n' "$MOCK_COMMIT"
"""
MOCK_DOCKER = """#!/bin/sh
set -eu
printf '%s\\n' "$@" > "$MOCK_CALL"
test "$1" = buildx
test "$2" = imagetools
test "$3" = inspect
if [ "$#" = 4 ] && [ "$4" = "$MOCK_IMAGE" ]; then
    exit "$MOCK_INSPECT_EXIT"
fi
test "$#" = 6
test "$4" = "$MOCK_IMAGE"
test "$5" = --format
test "$6" = '{{json .Manifest.Digest}}'
printf '"%s"\\n' "$MOCK_DIGEST"
"""


class BuildImages(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Psych is Ruby's standard YAML parser. Preserve the YAML 1.2 Actions key `on`.
        parser = """doc = YAML.safe_load(File.read(ARGV.fetch(0)))
        doc['on'] = doc.delete(true) if doc.key?(true)
        puts JSON.generate(doc)"""
        cls.workflow = json.loads(subprocess.check_output(
            ["ruby", "-ryaml", "-rjson", "-e", parser, str(WORKFLOW)],
            text=True,
        ))
        cls.jobs = cls.workflow["jobs"]

    def step(self, job, *, name=None, id=None):
        key, value = ("name", name) if name is not None else ("id", id)
        steps = [step for step in self.jobs[job]["steps"] if step.get(key) == value]
        self.assertEqual(len(steps), 1)
        return steps[0]

    def test_publication_contract(self):
        dispatch = self.workflow["on"]["workflow_dispatch"]["inputs"]
        self.assertEqual(dispatch["ref"]["default"], "develop")
        self.assertIs(dispatch["verifier"]["default"], True)
        self.assertEqual(self.workflow["on"]["push"]["branches"], ["main"])
        self.assertEqual(self.workflow["env"], {"UPSTREAM": UPSTREAM, "REGISTRY": REGISTRY})
        self.assertEqual(self.workflow["permissions"]["packages"], "write")
        self.assertEqual(self.jobs["verifier"]["if"],
                         "${{ github.event_name != 'workflow_dispatch' || inputs.verifier }}")
        for job in self.jobs.values():
            checkout = job["steps"][0]
            self.assertTrue(checkout["uses"].startswith("actions/checkout@"))
            self.assertEqual(checkout["with"], {
                "repository": UPSTREAM, "ref": "${{ inputs.ref || 'develop' }}",
            })
            login = next(step for step in job["steps"]
                         if step.get("uses", "").startswith("docker/login-action@"))
            self.assertEqual(login["with"]["registry"], "ghcr.io")
        image_contract = (
            ("app", "web", "infra/web/Dockerfile", "mathesis-web", "sha", True),
            ("app", "api", "infra/api/Dockerfile", "mathesis-api", "sha", True),
            ("verifier", "Lean base", "infra/verifier/Lean.Dockerfile", "mathesis-lean", "pin", False),
            ("verifier", "Verifier (builds and runs the real Lean proof checks)",
             "infra/verifier/Dockerfile", "mathesis-verifier", "sha", True),
        )
        for job, name, dockerfile, image, key, latest in image_contract:
            with self.subTest(image=image):
                step = self.step(job, name=name)
                self.assertTrue(step["uses"].startswith("docker/build-push-action@"))
                inputs = step["with"]
                self.assertEqual(inputs["file"], dockerfile)
                self.assertEqual(inputs["platforms"], "linux/amd64")
                self.assertIs(inputs["push"], True)
                tag = f"${{{{ env.REGISTRY }}}}/{image}:"
                expected = [tag + f"${{{{ steps.src.outputs.{key} }}}}"]
                if latest:
                    expected.append(tag + "latest")
                self.assertEqual(inputs["tags"].splitlines(), expected)
        self.assertEqual(self.step("verifier", name="Lean base")["if"],
                         "steps.base.outputs.exists == 'false'")
        self.assertEqual(self.step(
            "verifier", name="Verifier (builds and runs the real Lean proof checks)",
        )["with"]["build-args"], "LEAN_IMAGE=${{ steps.lean.outputs.ref }}")

    def test_sha_cache_decision_and_digest_binding(self):
        with TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            bin_path = workspace / "bin"
            bin_path.mkdir()
            # Linux's sha256sum is absent on some local macOS hosts. Use the
            # same stdin SHA-256 contract without relying on a local utility.
            hash_command = f"#!{sys.executable}\nimport hashlib, sys\nprint(hashlib.sha256(sys.stdin.buffer.read()).hexdigest() + '  -')\n"
            for name, source in (("git", MOCK_GIT), ("docker", MOCK_DOCKER),
                                 ("sha256sum", hash_command)):
                command = bin_path / name
                command.write_text(source)
                command.chmod(0o700)
            inputs = workspace / "infra/verifier"
            inputs.mkdir(parents=True)
            for name, contents in zip(LEAN_FILES, LEAN_INPUTS):
                (inputs / name).write_bytes(contents)

            output = workspace / "output"
            calls = workspace / "calls"
            env = {
                "PATH": os.pathsep.join((str(bin_path), "/usr/bin", "/bin")),
                "GITHUB_OUTPUT": str(output),
                "MOCK_CALL": str(calls),
                "MOCK_COMMIT": COMMIT,
                "MOCK_DIGEST": DIGEST,
                "REGISTRY": REGISTRY,
            }

            def run(job, id, pin=None):
                script = self.step(job, id=id)["run"]
                if pin is not None:
                    self.assertIn("${{ steps.src.outputs.pin }}", script)
                    script = script.replace("${{ steps.src.outputs.pin }}", pin)
                self.assertNotIn("${{", script)
                output.write_text("")
                subprocess.run(["/bin/sh", "-eu", "-c", script], cwd=workspace, env=env, check=True)
                return dict(line.split("=", 1) for line in output.read_text().splitlines())

            self.assertEqual(run("app", "src"), {"sha": COMMIT})
            expected_pin = hashlib.sha256(b"".join(LEAN_INPUTS)).hexdigest()[:12]
            result = run("verifier", "src")
            self.assertEqual(result, {"sha": COMMIT, "pin": expected_pin})
            image = f"{REGISTRY}/mathesis-lean:{result['pin']}"
            env["MOCK_IMAGE"] = image
            for exit_code, exists in ((0, "true"), (1, "false")):
                with self.subTest(inspect_exit=exit_code):
                    env["MOCK_INSPECT_EXIT"] = str(exit_code)
                    self.assertEqual(run("verifier", "base", result["pin"]), {"exists": exists})
                    self.assertEqual(calls.read_text().splitlines(),
                                     ["buildx", "imagetools", "inspect", image])
            self.assertEqual(run("verifier", "lean", result["pin"]),
                             {"ref": f"{REGISTRY}/mathesis-lean@{DIGEST}"})
            self.assertEqual(calls.read_text().splitlines(), [
                "buildx", "imagetools", "inspect", image, "--format", "{{json .Manifest.Digest}}",
            ])


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]], verbosity=2)
