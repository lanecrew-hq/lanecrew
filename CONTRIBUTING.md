# Contributing

Bug reports are most useful with the output of `lane doctor`, `lane log` and the end of `.lanecrew/logs/conductor.log`. Look through
them for names and paths that you do not want to publish.

## Working on the code

You need Python 3.11 or newer and Git 2.38 or newer. There is nothing else to install.

```sh
python tests/run.py                      # everything: a minute on Linux, several on Windows
python tests/run.py test_queue           # one module
python tests/run.py test_queue.Conflicts # one class
uvx ruff check . && uvx ruff format --check .
```

`uv run lane demo` runs the command from your checkout, and `uv tool install --editable .` puts it on your `PATH`. To try the plugin:
`claude --plugin-dir ./plugin`.

Each test class may take 400 seconds. On a computer that is busy with other things, set `LANECREW_TEST_LIMIT` to more.

The tests use real Git repositories in the temporary folder. GitHub is played by the class `GitHub` in `tests/test_github.py`, which
answers like the real API as far as lanecrew uses it. If you change what is sent to GitHub, try it once with a real repository.

When you change the merge queue, also run the simulation:

```sh
python tests/simulate.py 1 50            # fifty random histories, about ten seconds each on Linux
python tests/simulate.py 17 1 -v         # number 17 again, with everything that happens in it
```

People push, label and close at any moment, tests are slow, red or cancelled, the network fails, and the conductor dies between any two
operations. Whatever happens, only what was queued and tested may land, nobody may be blamed for the fault of another one, and in the
end nothing may be left without an answer.

## What a change needs

- A test that fails without it.
- The standard library only, and Linux, macOS and Windows.
- An entry in `docs/` when a command or a setting changes. `tests/test_docs.py` notices when they disagree.
- Error messages that say what to do next.
- For the hooks: no slower than before. They run after every tool call, so they load modules only when they need them.

[The design notes](docs/design-notes.md) say why things are the way they are, and which module does what.
