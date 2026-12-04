"""Exercise offset paging, bounded projection, and credential masking."""

import json
import os
from contextlib import contextmanager

if __package__:
    from ._support import TempDirTestCase
else:
    from _support import TempDirTestCase

from codex_orch import live_events


RUN_ID = "a" * 32


def line(event):
    return (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")


def item(event_type, kind, **fields):
    return {"type": event_type, "item": {"type": kind, **fields}}


class LiveEventsTests(TempDirTestCase):
    @property
    def events_path(self):
        return self.temp / "events.jsonl"

    @contextmanager
    def events_file(self, contents):
        self.events_path.write_bytes(contents)
        with self.events_path.open("rb") as stream:
            yield stream.fileno()

    def page(self, fd, **kwargs):
        return live_events.read_events_page(fd, run_id=RUN_ID, **kwargs)

    def test_split_unicode_line_preserves_byte_offsets_and_descriptor_position(self):
        prefix = b'{"type":"item.completed","item":{"type":"agent_message","id":"m","text":"'
        text = "x" * (4095 - len(prefix)) + "汉字"
        # Use the compact prefix above to position the first Chinese character at byte 4095.
        message = prefix + text.encode("utf-8") + b'"}}\n'
        self.assertEqual(message[4095:4098], "汉".encode())
        ending = line({"type": "turn.completed", "usage": {"input_tokens": 77, "cached_input_tokens": True}})
        cache = {}
        with self.events_file(message + ending) as fd:
            os.lseek(fd, 17, os.SEEK_SET)
            first = self.page(fd, max_scan_bytes=4096, continuation_cache=cache)
            self.assertEqual(first["events"], [])
            self.assertEqual(first["next_offset"], 0)
            self.assertTrue(first["has_more"])
            second = self.page(fd, max_scan_bytes=4096, continuation_cache=cache,
                               expected_generation=first["generation"], offset=first["next_offset"])
            self.assertEqual(os.lseek(fd, 0, os.SEEK_CUR), 17)
        projected, completed = second["events"]
        self.assert_fields(projected, kind="agent_message", start_offset=0, end_offset=len(message),
                           text=text, text_bytes=len(text.encode()), truncated=False)
        self.assert_fields(completed, start_offset=len(message), end_offset=len(message + ending), kind="turn_completed")
        self.assertEqual(completed["usage"], {key: 77 if key == "input_tokens" else None for key in (
            "input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens", "reasoning_output_tokens",
        )})
        self.assertEqual(second["next_offset"], len(message + ending))
        self.assertFalse(second["has_more"])
        self.assertEqual(cache, {})

    def test_command_events_keep_item_ids_and_completion_order(self):
        content = b"".join(line(event) for event in (
            {"type": "thread.started", "thread_id": "thread"}, {"type": "turn.started"},
            item("item.started", "command_execution", id="one", status="in_progress", command="echo 1"),
            item("item.started", "command_execution", id="two", status="in_progress", command="echo 2"),
            item("item.completed", "command_execution", id="two", status="failed", exit_code=7,
                 command="echo 2", aggregated_output="字" * 1400),
            item("item.completed", "command_execution", id="one", status="completed", exit_code=0, command="echo 1"),
        ))
        with self.events_file(content) as fd:
            first = self.page(fd, max_events=4)
            second = self.page(fd, offset=first["next_offset"])
        self.assertTrue(first["has_more"])
        self.assert_fields(first["events"][0], kind="thread_started", thread_id="thread")
        self.assertEqual([event["kind"] for event in first["events"][1:]],
                         ["turn_started", "command_started", "command_started"])
        self.assertEqual([event["item_id"] for event in first["events"][2:]], ["one", "two"])
        self.assertEqual([event["item_id"] for event in second["events"]], ["two", "one"])
        self.assert_fields(second["events"][0], kind="command_completed", status="failed", exit_code=7,
                           output_bytes=4200, output_preview="字" * 1365, output_truncated=True)
        self.assertEqual(second["next_offset"], len(content))

    def test_file_changes_and_agent_message_projection(self):
        message = "z" * (24 * 1024)
        entries = [dict(kind="add", path=f"file-{n}") for n in range(103)]
        contents = b"".join(line(event) for event in (
            item("item.started", "file_change", id="changes", status="in_progress", changes=entries),
            item("item.completed", "file_change", id="changes", status="completed", changes=entries),
            item("item.started", "agent_message", id="answer", text="private intermediate field"),
            item("item.completed", "agent_message", id="answer", text=message),
            {"type": "other.custom", "payload": "private payload"},
            {"type": "turn.failed", "error": {"message": "字" * 350}},
        ))
        with self.events_file(contents) as fd:
            page = self.page(fd)
        started, completed, intermediate, final, other, error = page["events"]
        for event, kind in ((started, "file_change_started"), (completed, "file_change_completed")):
            self.assert_fields(event, kind=kind, item_id="changes", changes=entries[:100],
                               total_changes=103, truncated=True)
        self.assert_fields(intermediate, kind="other", event_type="item.started")
        self.assertEqual(set(intermediate), {"kind", "event_type", "start_offset", "end_offset"})
        self.assert_fields(final, kind="agent_message", text=message, text_bytes=24576, truncated=False)
        self.assert_fields(other, kind="other", event_type="other.custom")
        self.assert_fields(error, kind="error", message="字" * 341, truncated=True)
        self.assertNotIn("private", json.dumps(page))

    def test_malformed_and_oversized_lines_are_markers_with_exact_offsets(self):
        malformed = [b'{bad}\n', b'{"type":"turn.completed","usage":{"input_tokens":NaN}}\n', b'[]\n']
        oversized = b"x" * (1048576 + 32) + b"\n"
        valid = line({"type": "turn.started"})
        start = sum(map(len, malformed))
        contents = b"".join(malformed) + oversized + valid
        cache = {}
        with self.events_file(contents) as fd:
            page = self.page(fd, max_scan_bytes=262144, continuation_cache=cache)
            self.assertEqual([event["kind"] for event in page["events"]], ["malformed_event"] * 3)
            self.assertEqual([event["raw_bytes"] for event in page["events"]], list(map(len, malformed)))
            self.assertEqual(page["next_offset"], start)
            for _ in range(3):
                self.assertTrue(page["has_more"])
                page = self.page(fd, offset=start, max_scan_bytes=262144, continuation_cache=cache)
                self.assertEqual(page["events"], [])
                self.assertEqual(page["next_offset"], start)
            page = self.page(fd, offset=start, max_scan_bytes=262144, continuation_cache=cache)
        self.assertEqual(page["events"][0], {
            "kind": "oversized_event", "raw_bytes": len(oversized),
            "start_offset": start, "end_offset": start + len(oversized),
        })
        self.assertEqual(page["events"][1]["kind"], "turn_started")
        self.assertEqual(page["next_offset"], len(contents))
        self.assertEqual(cache, {})

    def test_oversized_partial_tail_drops_buffer_without_advancing(self):
        cache = {}
        with self.events_file(b"x" * 18) as fd:
            first = self.page(fd, max_scan_bytes=10, max_line_bytes=12, continuation_cache=cache, terminal=True)
            self.assertTrue(first["has_more"])
            second = self.page(fd, max_scan_bytes=10, max_line_bytes=12, continuation_cache=cache, terminal=True)
            state, = cache.values()
            self.assertTrue(state.oversized)
            self.assertFalse(state.data)
            self.assert_fields(second, events=[], next_offset=0, has_more=False, incomplete_tail=True)
            with self.events_path.open("ab") as stream:
                stream.write(b"\n")
            third = self.page(fd, max_scan_bytes=10, max_line_bytes=12, continuation_cache=cache)
        self.assert_fields(third, next_offset=19, has_more=False, incomplete_tail=False)
        self.assert_fields(third["events"][0], kind="oversized_event", raw_bytes=19)

    def test_generations_offsets_and_partial_tail(self):
        valid = line({"type": "turn.started"})
        partial = b'{"type":"turn.started"'
        cache = {}
        with self.events_file(valid + partial) as fd:
            generation = self.page(fd, max_events=1)["generation"]
            for terminal in (False, True):
                page = self.page(fd, offset=len(valid), terminal=terminal, continuation_cache=cache)
                self.assert_fields(page, events=[], next_offset=len(valid), has_more=False, incomplete_tail=terminal)
            for offset in (-1, 1):
                with self.assertRaises(live_events.InvalidOffsetError) as error:
                    self.page(fd, offset=offset)
                self.assertEqual(error.exception.status_code, 400)
            self.events_path.rename(self.temp / "previous-events.jsonl")
            with self.events_file(valid) as replacement:
                with self.assertRaises(live_events.ResetRequiredError) as error:
                    self.page(replacement, expected_generation=generation)
                self.assertEqual(error.exception.status_code, 409)
                self.assertNotEqual(error.exception.generation, generation)
                self.assert_fields(self.page(replacement, offset=len(valid), terminal=True),
                                   events=[], has_more=False, incomplete_tail=False)
                self.events_path.write_bytes(b"")
                with self.assertRaises(live_events.ResetRequiredError):
                    self.page(replacement, offset=len(valid))

    def test_redaction_masks_quoted_flags_env_and_headers_before_truncation(self):
        flags = (
            '--token "canary-one with spaces"', "--api-key=canary-two", "--apikey canary-three",
            "--password='canary-four with spaces'", "--passwd canary-five", "--secret canary-six",
            "--auth canary-seven", "--bearer canary-eight", '-H "Authorization: Bearer canary-nine"',
            "--header='Cookie: a=canary-ten; b=canary-eleven'", "-H'X-Api-Key: canary-twelve'",
            '--header "X-Auth: canary-thirteen"', "--header X-Auth: canary-fourteen",
            "export ACCESS_TOKEN='canary-fifteen with spaces'", "OPENAI_API_KEY=canary-sixteen",
            r"APP_COOKIE=canary-seventeen\ with\ spaces; echo ok", "credential=canary-eighteen",
            "sk-12345678901234567890", "https://user:canary-nineteen@example.test",
            'export "ACCESS_TOKEN=canary-twenty with spaces"',
            '\"--token\" canary-twenty-one', "--secret " + chr(92) + "\n  'canary-twenty-two'",
            "-H $'Cookie: session=canary-twenty-three'",
        )
        for text in flags:
            with self.subTest(text=text):
                redacted = live_events.redact_untrusted_text(text, mask_cli_args=True)
                self.assertNotIn("canary", redacted)
                self.assertNotIn("sk-12345678901234567890", redacted)
                self.assertIn("[REDACTED]", redacted)
        self.assertEqual(live_events.truncate_utf8("ab汉字", 6), ("ab汉", True))
        self.assertEqual(live_events.redact_untrusted_text("--token unrecognized-secret"), "--token unrecognized-secret")
        source = "x" * 492 + " --token long-sensitive-canary " + "汉" * 20
        with self.events_file(line(item("item.completed", "command_execution", command=source))) as fd:
            event, = self.page(fd)["events"]
        self.assertNotIn("sensitive", event["command"])
        self.assertTrue(event["command_truncated"])
        self.assertLessEqual(len(event["command"].encode()), 512)

    def test_curl_credentials_cover_long_and_short_shell_argument_forms(self):
        for flag in ("--user", "--proxy-user", "-u", "-U"):
            for form in (
                "{flag} service:canary", "{flag}=service:canary", "{flag} = service:canary",
                '{flag} "service:canary"', "{flag} 'service:canary'",
                '{flag}="service:canary"', "{flag}='service:canary'",
                '"{flag}" "service:canary"', r'{flag} "service:canary\" with spaces"',
                r"{flag} service:canary\ tail", r'{flag} \"service:canary with spaces; still private\"',
                "{flag} " + chr(92) + "\n  service:canary", '{flag} "service:canary with spaces',
                '{flag} "service:canary\nprivate continuation"',
                "{flag} service:canary" + chr(92) + "\nprivate",
            ):
                with self.subTest(flag=flag, form=form):
                    command = "curl " + form.format(flag=flag)
                    redacted = live_events.redact_untrusted_text(command, mask_cli_args=True)
                    self.assertIn("[REDACTED]", redacted)
                    self.assertNotRegex(redacted, r"service|canary|spaces|tail|private")
                    self.assertEqual(live_events.redact_untrusted_text(command), command)
        for command in (
            "tool --user canary", "tool --proxy-user canary", "tool -uservice:canary", "tool -Uservice:canary",
            'tool -u"canary"', "tool -U'canary'", 'tool -u" canary"', "tool -U' canary'",
            "tool -u=canary", 'tool -U="canary"',
            "curl -u canary", "/usr/bin/curl -U canary", "curl.exe -ucanary", "curl -U 'canary'",
            'bash -lc "curl -u canary"', 'echo ok && bash -lc "echo ok; /usr/bin/curl -U canary"',
        ):
            with self.subTest(command=command):
                redacted = live_events.redact_untrusted_text(command, mask_cli_args=True)
                self.assertIn("[REDACTED]", redacted)
                self.assertNotIn("canary", redacted)

    def test_noncredential_u_flags_and_user_agent_are_preserved(self):
        for separator in (" && ", " || ", "; ", " | ", "\n"):
            command = separator.join((
                "python3 -u app.py", "git push -u origin main", "diff -u old.py new.py",
                "sort -u list.txt", 'python3 "-u" app.py', "curl --url https://example.invalid --user-agent browser",
            ))
            with self.subTest(separator=separator):
                self.assertEqual(live_events.redact_untrusted_text(command, mask_cli_args=True), command)
        command = 'bash -lc "python3 -u app.py; curl -u canary; sort -u list.txt"'
        self.assertEqual(live_events.redact_untrusted_text(command, mask_cli_args=True),
                         command.replace("canary", "[REDACTED]"))

    def test_curl_credentials_are_masked_before_command_preview_truncation(self):
        for flag in ("--user", "--proxy-user", "-u", "-U"):
            with self.subTest(flag=flag):
                prefix = "curl " + "x" * (501 - len(flag)) + f" {flag} "
                secret = '"private user:' + "z" * 100 + '"'
                source = prefix + secret + " " + "x" * 100
                with self.events_file(line(item("item.started", "command_execution", command=source))) as fd:
                    event, = self.page(fd)["events"]
                self.assertTrue(event["command_truncated"])
                self.assertEqual(event["command"], (prefix + "[REDACTED]" + " " + "x" * 100)[:512])

    def test_completed_error_items_project_transport_fallback_and_redact_before_truncation(self):
        transport = "Falling back from WebSockets to HTTPS transport. stream disconnected before completion"
        source = [
            item("item.completed", "error", id="item_0", message=transport),
            item("item.completed", "error", id="item_1", error={
                "message": 'Retry with curl --user "service:canary" OPENAI_API_KEY=key-canary ' + "x" * 1100,
            }),
            item("item.completed", "error", id="item_2", error="fallback error"),
            item("item.completed", "error", id="item_3", text="fallback text"),
            item("item.started", "error", id="item_4", message="unprojected"),
        ]
        with self.events_file(b"".join(map(line, source))) as fd:
            first, bounded, plain, text, started = self.page(fd)["events"]
        self.assert_fields(first, kind="error", item_id="item_0", message=transport, truncated=False)
        self.assert_fields(bounded, kind="error", item_id="item_1", truncated=True)
        self.assertEqual(len(bounded["message"].encode()), 1024)
        self.assertIn("curl --user [REDACTED] OPENAI_API_KEY=[REDACTED]", bounded["message"])
        self.assertNotIn("canary", bounded["message"])
        self.assert_fields(plain, kind="error", item_id="item_2", message="fallback error")
        self.assert_fields(text, kind="error", item_id="item_3", message="fallback text")
        self.assert_fields(started, kind="other", event_type="item.started")
        self.assertNotIn("message", started)

    def test_reasoning_projects_completed_text_and_summary_forms(self):
        bounded = "x" * 4060 + ' curl --user "name:reasoning-canary" ' + "汉" * 10
        source = [
            item("item.completed", "reasoning", id="text", text="推理", summary="ignored"),
            item("item.completed", "reasoning", id="summary", text=" ", summary="summary text"),
            item("item.completed", "reasoning", id="parts", summary=["first", {}, 1, {"text": "second"}]),
            item("item.completed", "reasoning", id="bounded", text=bounded),
            item("item.started", "reasoning", id="started", text="unprojected"),
        ]
        with self.events_file(b"".join(map(line, source))) as fd:
            text, summary, parts, preview, started = self.page(fd)["events"]
        self.assert_fields(text, kind="reasoning", item_id="text", text="推理", text_bytes=6, truncated=False)
        self.assert_fields(summary, kind="reasoning", item_id="summary", text="summary text", truncated=False)
        self.assert_fields(parts, kind="reasoning", item_id="parts", text="first\nsecond", truncated=False)
        self.assert_fields(preview, kind="reasoning", item_id="bounded", text_bytes=len(bounded.encode()),
                           truncated=True)
        self.assertIn("curl --user [REDACTED]", preview["text"])
        self.assertNotIn("canary", preview["text"])
        self.assertLessEqual(len(preview["text"].encode()), 4096)
        self.assert_fields(started, kind="other", event_type="item.started")
        self.assertNotIn("text", started)

    def test_blank_reasoning_and_updates_advance_cursor_without_projecting_reasoning(self):
        skipped = b"".join(map(line, [
            item("item.completed", "reasoning", id="empty-text", text=""),
            item("item.completed", "reasoning", id="empty-summary", summary=[]),
            item("item.completed", "reasoning", id="whitespace", text=" \t", summary=["\n", {"text": " "}]),
            item("item.updated", "reasoning", id="revised", text="Draft summary"),
        ]))
        completed = line(item("item.completed", "reasoning", id="revised", text="\n\n**Plan**\n\nBody"))
        with self.events_file(skipped + completed) as fd:
            first = self.page(fd, max_events=4)
            second = self.page(fd, offset=first["next_offset"])
        self.assertEqual(first["next_offset"], len(skipped))
        self.assertEqual([(event["kind"], event["event_type"]) for event in first["events"]],
                         [("other", "item.completed")] * 3 + [("other", "item.updated")])
        self.assertEqual(second["next_offset"], len(skipped) + len(completed))
        projected, = second["events"]
        self.assert_fields(projected, kind="reasoning", item_id="revised", text="\n\n**Plan**\n\nBody")

    def test_response_budget_leaves_unread_complete_events_for_next_page(self):
        message = line(item("item.completed", "agent_message", id="m", text="x" * 32768))
        contents = message * 5
        with self.events_file(contents) as fd:
            first = self.page(fd, now=100)
            self.assertEqual(len(first["events"]), 3)
            self.assertLessEqual(len(json.dumps(first).encode()), 131072)
            self.assertTrue(first["has_more"])
            second = self.page(fd, offset=first["next_offset"], now=100)
            self.assertEqual(len(second["events"]), 2)
            self.assertEqual(second["next_offset"], len(contents))
            self.assertFalse(second["has_more"])
            one = self.page(fd, max_events=1, now=100)
            exact = self.page(fd, max_response_bytes=len(json.dumps(one).encode()), now=100)
            self.assertEqual(exact, one)


class RunArtifactsTests(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.attempt = self.temp / "attempt"
        self.attempt.mkdir(mode=0o700)
        info = self.attempt.stat()
        self.index = {"attempt_dir": self.attempt, "attempt_dev": str(info.st_dev), "attempt_ino": str(info.st_ino)}

    def read(self):
        return live_events.read_run_artifacts(self.index, run_id=RUN_ID)

    def write_json(self, name, record):
        (self.attempt / name).write_text(json.dumps(record), encoding="utf-8")

    def test_missing_malformed_and_oversized_artifacts(self):
        empty = {"v": 1, "run_id": RUN_ID, "summary": None, "verification": None, "patch": None, "stderr": None}
        self.assertEqual(self.read(), (empty, (None,) * 4))
        (self.attempt / "summary.json").write_bytes(b'{"duration_s":NaN}')
        (self.attempt / "verification.json").write_bytes(b'{}' + b' ' * 262143)
        payload, fingerprint = self.read()
        self.assertEqual(payload, empty)
        self.assertEqual(fingerprint[0][0], "summary.json")
        self.assertEqual(fingerprint[1][0], "verification.json")

    def test_summary_projects_allowlisted_values_and_bounds_nested_text(self):
        secret = "OPENAI_API_KEY=summary-canary"
        self.write_json("summary.json", {
            "status": "failed", "duration_s": 2.5, "commands": 3, "structured_valid": False,
            "modified_files": [secret] + ["汉" * 200] * 101, "unexpected": "private",
            "tokens": {"input": 10, "cached": True, "output": 2, "other": 20},
            "provenance": {"scope": "wrapper_arguments", "model": {"source": secret, "value": None, "extra": "drop"},
                           "reasoning_effort": {"source": "routed_flag", "value": "high"}, "extra": "drop"},
            "resume_bloat_reasons": [secret] * 17,
            "failure_summary": {"causes": [{"message": secret}], "password": "bare-canary",
                                "long": "x" * 4097, "nested": {"a": {"b": {"c": {"d": "too deep"}}}}},
            "tdd": {"enabled": True, "red_ok": True, "green_ok": False, "status": secret, "extra": "drop"},
            "path_policy": {"protected_violations": [secret] * 110, "allowed_violations": ["src/file.py"],
                            "extra": "drop"},
        })
        summary = self.read()[0]["summary"]
        masked = "OPENAI_API_KEY=[REDACTED]"
        self.assert_fields(summary, status="failed", duration_s=2.5, commands=3, structured_valid=False,
                           tokens={"input": 10, "output": 2}, resume_bloat_reasons=[masked] * 16,
                           tdd={"enabled": True, "red_ok": True, "green_ok": False, "status": masked})
        self.assertEqual(len(summary["modified_files"]), 100)
        self.assertEqual(summary["modified_files"][0], masked)
        self.assertEqual(len(summary["modified_files"][1].encode()), 510)
        self.assertEqual(summary["provenance"]["model"], {"source": masked, "value": None})
        self.assertEqual(summary["failure_summary"]["causes"], [{"message": masked}])
        self.assertEqual(summary["failure_summary"]["password"], "[REDACTED]")
        self.assertEqual(len(summary["failure_summary"]["long"]), 4096)
        self.assertEqual(summary["path_policy"], {"protected_violations": [masked] * 100,
                                                  "allowed_violations": ["src/file.py"]})
        self.assertNotIn("canary", json.dumps(summary))
        self.assertNotIn("too deep", json.dumps(summary))
        self.assertNotIn("extra", json.dumps(summary))
        self.assertNotIn("unexpected", summary)
        self.write_json("summary.json", {"modified_files": 4, "failure_summary": secret + " " + "x" * 4096})
        summary = self.read()[0]["summary"]
        self.assertEqual(summary["modified_files"], 4)
        self.assertEqual(len(summary["failure_summary"]), 4096)
        self.assertTrue(summary["failure_summary"].startswith(masked))

    def test_summary_projects_only_bounded_patch_metadata(self):
        secret = "OPENAI_API_KEY=patch-canary"
        self.write_json("summary.json", {"patch": {
            "basis": "pre_run_tree", "capture_status": "skipped", "custody_verified": False,
            "partial": True, "patch_bytes": 0, "reason": secret + " " + "x" * 300,
            "changed_files": [secret] + ["汉" * 200] * 101, "patch_file": "/private/sensitive/changes.patch",
            "pre_tree_oid": "1" * 40, "post_tree_oid": "2" * 40, "extra": "private",
        }})
        patch = self.read()[0]["summary"]["patch"]
        self.assertEqual(patch, {
            "basis": "pre_run_tree", "capture_status": "skipped", "custody_verified": False,
            "partial": True, "patch_bytes": 0, "reason": ("OPENAI_API_KEY=[REDACTED] " + "x" * 300)[:256],
            "changed_files": ["OPENAI_API_KEY=[REDACTED]"] + ["汉" * 170] * 99,
        })

        self.write_json("summary.json", {"patch": {
            "basis": "a" * 80, "capture_status": "b" * 80, "custody_verified": "true",
            "partial": 1, "patch_bytes": True, "reason": ["private"], "changed_files": "private",
        }})
        self.assertEqual(self.read()[0]["summary"]["patch"], {"basis": "a" * 64, "capture_status": "b" * 64})

    def test_verification_projects_bounded_tails_and_redacts_separate_argv_credentials(self):
        secret = "OPENAI_API_KEY=verification-canary"
        masked = "OPENAI_API_KEY=[REDACTED]"
        self.write_json("verification.json", {
            "ok": False, "trust_mode": "host", "home_isolated": True, "non_git": False,
            "cwd_rel": secret, "policy_source": "x" * 257, "argv": ["tool", "--token", "argv-canary"],
            "error": secret + " " + "x" * 2048, "stdout_tail": secret + " " + "x" * 16384,
            "stderr_tail": "previously cut", "stderr_truncated": True, "private": "drop",
            "protected_violations": [secret], "allowed_violations": ["src/other.py"],
            "red_ok": True, "green_ok": False,
            "red": {"ok": True, "exit_code": 1, "argv": ["curl", "-u", "name:argv-canary"],
                    "stderr_tail": secret + " " + "x" * 8192, "outcome": secret, "private": "drop"},
            "green": {"ok": False, "cancelled": True, "argv": ["pytest"] + ["arg"] * 64,
                      "stdout_tail": secret, "outcome": {"green_valid": False, "reason": secret, "private": "drop"}},
        })
        verification = self.read()[0]["verification"]
        self.assert_fields(verification, ok=False, trust_mode="host", home_isolated=True, non_git=False,
                           cwd_rel=masked, argv=["tool", "--token", "[REDACTED]"], red_ok=True, green_ok=False,
                           protected_violations=[masked], allowed_violations=["src/other.py"],
                           stdout_truncated=True, stderr_truncated=True)
        self.assertEqual(len(verification["policy_source"]), 256)
        self.assertEqual(len(verification["error"]), 2048)
        self.assertEqual(len(verification["stdout_tail"]), 16384)
        self.assert_fields(verification["red"], ok=True, exit_code=1, outcome=masked, stderr_truncated=True,
                           argv=["curl", "-u", "[REDACTED]"])
        self.assertEqual(len(verification["red"]["stderr_tail"]), 8192)
        self.assert_fields(verification["green"], ok=False, cancelled=True, stdout_tail=masked, stdout_truncated=False,
                           outcome={"green_valid": False, "reason": masked})
        self.assertEqual(len(verification["green"]["argv"]), 64)
        self.assertNotIn("canary", json.dumps(verification))
        self.assertNotIn("private", json.dumps(verification))

    def test_patch_prefix_and_stderr_clean_line_tail_use_exact_sizes(self):
        secret = b"OPENAI_API_KEY=artifact-canary"
        prefix = b"+ " + secret + b"\n"
        patch = prefix + b"x" * (1024 * 1024)
        stderr = b"outside-tail\n" + b"x" * 32768 + b"partial-line\n" + secret + b"\nlast line\n"
        (self.attempt / "changes.patch").write_bytes(patch)
        (self.attempt / "stderr.log").write_bytes(stderr)
        payload, fingerprint = self.read()
        self.assert_fields(payload["patch"], total_bytes=len(patch), truncated=True)
        self.assertEqual(payload["patch"]["text"], "+ OPENAI_API_KEY=[REDACTED]\n" + "x" * (262145 - len(prefix)))
        self.assertEqual(payload["stderr"], {"text": "OPENAI_API_KEY=[REDACTED]\nlast line\n",
                                             "total_bytes": len(stderr), "truncated": True})
        for entry, name in zip(fingerprint[2:], ("changes.patch", "stderr.log")):
            info = (self.attempt / name).stat()
            self.assertEqual(entry, (name, info.st_ino, info.st_size, info.st_mtime_ns))

    def test_symlinked_artifacts_and_replaced_attempt_directory_are_rejected(self):
        target = self.temp / "target"
        target.write_bytes(b"never read this")
        for section, filename in (("patch", "changes.patch"), ("stderr", "stderr.log")):
            (self.attempt / filename).symlink_to(target)
            self.assertIsNone(self.read()[0][section])
        self.attempt.rename(self.temp / "original")
        self.attempt.mkdir(mode=0o700)
        for name in ("summary.json", "verification.json", "changes.patch", "stderr.log"):
            (self.attempt / name).write_bytes(b'{"status":"never read this"}')
        payload, fingerprint = self.read()
        self.assert_fields(payload, summary=None, verification=None, patch=None, stderr=None)
        self.assertEqual(fingerprint, (None,) * 4)
