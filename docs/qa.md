# Bounded plugin QA

Use the same entry point as GitHub Actions for Linux QA. It uses Python's standard library and Linux child-process supervision.

```sh
python3 -B .github/scripts/run_qa.py
python3 -B .github/scripts/run_qa.py python3 -B -m unittest discover -s tests -p test_storage.py -v
```

The default test deadline is 180 seconds, followed by a five-second grace period before forced termination. `RSS_QA_TIMEOUT_SECONDS` and `RSS_QA_KILL_AFTER_SECONDS` accept positive whole seconds. On a deadline, interrupt, or test command exit, the supervisor collects the test process group, including ordinary subprocesses. A successful command that leaves subprocesses behind fails QA. Containers and tools that detach into another session still require their own cleanup and time limits.

An interactive tool's output polling deadline or cancellation status alone does not prove that the test worker exited. Keep the runner in front of one-off RSS probes, and verify process exit and lock release when investigating a cancelled run. The supervisor handles catchable signals; a tool that directly kills the supervisor with `SIGKILL` needs its own process-group cleanup. Retain any unique diagnostics before cleaning a test directory.
