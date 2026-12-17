import os
import shutil
import stat
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from repo_agent.agent import AgentError, run_agent, validate_result


class FakeClaudeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="repo-agent-agent-test-")
        self.observed = os.path.join(self.tmp, "observed")
        os.makedirs(self.observed)
        self.script = os.path.join(self.tmp, "claude")
        content = f"""#!/bin/sh
cat > "{self.observed}/prompt.txt"
env > "{self.observed}/env.txt"
printf '{{"type":"result","is_error":false,"structured_output":{{"status":"success","summary":"done","action":"task","pr_title":"t"}}}}'
"""
        with open(self.script, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.chmod(self.script, os.stat(self.script).st_mode | stat.S_IEXEC)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_run_agent_sanitizes_env_and_parses_result(self):
        os.environ["GH_TOKEN"] = "secret-token-should-not-leak"
        os.environ["GITHUB_TOKEN"] = "also-secret"
        try:
            result = run_agent(
                "hello prompt",
                self.tmp,
                self.script,
                model="test-model",
                base_url="https://example.invalid",
                api_key="llm-key",
                timeout=10,
            )
        finally:
            for key in ("GH_TOKEN", "GITHUB_TOKEN"):
                os.environ.pop(key, None)
        self.assertEqual(result["status"], "success")
        with open(os.path.join(self.observed, "prompt.txt"), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "hello prompt")
        with open(os.path.join(self.observed, "env.txt"), encoding="utf-8") as fh:
            env_text = fh.read()
        self.assertNotIn("secret-token-should-not-leak", env_text)
        self.assertNotIn("also-secret", env_text)
        self.assertIn("ANTHROPIC_AUTH_TOKEN=llm-key", env_text)
        self.assertIn("ANTHROPIC_BASE_URL=https://example.invalid", env_text)
        self.assertIn("ANTHROPIC_MODEL=test-model", env_text)

    def test_run_agent_timeout(self):
        slow = os.path.join(self.tmp, "slow")
        with open(slow, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\nexec sleep 5\n")
        os.chmod(slow, os.stat(slow).st_mode | stat.S_IEXEC)
        with self.assertRaises(AgentError) as ctx:
            run_agent("p", self.tmp, slow, "m", "u", "k", timeout=0.2)
        self.assertIn("timed out", str(ctx.exception))

    def test_validate_result(self):
        self.assertEqual(validate_result({"status": "answered", "summary": "x"})["status"], "answered")
        with self.assertRaises(AgentError):
            validate_result({"status": "weird", "summary": "x"})
        with self.assertRaises(AgentError):
            validate_result({"status": "success"})
        with self.assertRaises(AgentError):
            validate_result({"status": "success", "summary": "x", "action": "cherry-pick"})
        with self.assertRaises(AgentError):
            validate_result({"status": "success", "summary": "x", "resolved_files": "a.go"})


if __name__ == "__main__":
    unittest.main()
