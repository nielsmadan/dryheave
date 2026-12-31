# tui-test as a Python dependency, held by a child process

Status: accepted. Date: 2026-12-31. Supersedes
[0005](0005-tui-test-range-and-install.md).

A separately installed tui-test program was still the step most likely to stop a first
native run, and only dryheave used it. tui-test publishes a Python package with a
prebuilt native engine for macOS and Linux (glibc and musl). It has no command-line
program and no daemon: the terminal lives in the process that imports it.

Decisions:

- `tui-test` is an exact runtime dependency (`==0.1.2`), like psutil. Every install of
  a dryheave version drives terminals with the version it was tested with. Dependabot
  proposes updates, and patch and minor ones merge once CI passes; CI drives the real
  package, including every key dryheave presses. The version is still recorded per launch as `transport_version`.
- The package is imported in a child process that dryheave starts for each terminal,
  never in dryheave itself:
  - The child notices when dryheave dies, even from SIGKILL, because its request pipe
    closes. It then closes the terminal and ends the agent's process tree. The earlier
    daemon outlived a killed dryheave until the next resume.
  - The engine passes its own process environment to the agent. The child replaces its
    environment with the launch plan's, so dryheave's own variables stay out.
  - A hung or crashed native call costs one terminal, not the run.
- The child takes the daemon's place in `LaunchObservation.daemon`, so recorded runs load
  unchanged and recovery treats both alike.
- `tui_test` in `dryheave.toml` and `--tui-test` are accepted and not used; a run says so
  in one line. An error would break working setups, and honouring the path would keep a
  second transport alive.

Consequences:

- `init` finds the package and neither looks up releases nor asks. Its installer, the
  PATH search and the program version check remain only for an install without the
  package, which a normal install cannot produce, and can be removed.
- A platform without a wheel builds the engine from the source distribution, which needs
  a Rust toolchain.
- `command` evidence holds the operation, its outcome and the reply instead of a program's
  arguments, stdout and stderr. Arguments are left out: those of `run` hold the agent's
  environment. Runs recorded earlier keep the old form.
