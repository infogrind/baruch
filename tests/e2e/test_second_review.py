"""Regression tests for the findings of the second code review."""

import os
import shutil

import pytest
import yaml
from support import not_root, pin, run_restore_script, spread

import baruch.execute as execute
import baruch.scan as scan
from baruch import records

TV = "archive/tv"


def setup(env, shows=None, drives=("BK-6A",)):
    for name, size in (shows or {"Lost": 20_000, "Wire": 10_000}).items():
        env.nas.add_show(TV, name, episodes=2, size=size)
    env.nas.mark(TV)
    env.config(
        rules=[spread("tv", TV, list(drives))], drives=dict.fromkeys(drives, "10%")
    )
    env.ok("init")
    return [env.register(d) for d in drives]


def restore(env, drive, *args):
    r = run_restore_script(env, drive.path(".baruch/restore.sh"), *args)
    return r.returncode, r.stdout + r.stderr


def drop_record(drive, unit):
    recs = records.read(drive.root)
    del recs[unit]
    records.write(drive.root, recs)


def edit_config(env, change):
    path = env.config_dir / "config.yaml"
    doc = yaml.safe_load(path.read_text())
    change(doc)
    path.write_text(yaml.safe_dump(doc))


def last_log(env, what):
    return sorted((env.state_dir / "logs").glob(f"*{what}*"))[-1].read_text()


# Read-only folders, copied as such to the drive


def read_only(env, rel):
    folder = env.nas.path(rel)
    os.chmod(folder, 0o555)
    return folder


@not_root
def test_a_run_deletes_inside_a_read_only_folder_and_keeps_its_mode(env):
    (a,) = setup(env)
    env.nas.add(f"{TV}/Wire/mod/x.go", size=10)
    env.nas.add(f"{TV}/Wire/mod/y.go", size=10)
    folder = read_only(env, f"{TV}/Wire/mod")
    env.backup(a)
    os.chmod(folder, 0o755)
    env.nas.delete(f"{TV}/Wire/mod/x.go")
    read_only(env, f"{TV}/Wire/mod")

    r = env.backup(a)

    assert r.code == 0, r.out
    assert not a.exists("tv/Wire/mod/x.go") and a.exists("tv/Wire/mod/y.go")
    assert os.stat(a.path("tv/Wire/mod")).st_mode & 0o777 == 0o555


@not_root
def test_prune_deletes_read_only_folders(env):
    (a,) = setup(env)
    env.nas.add(f"{TV}/Wire/mod/sub/x.go", size=10)
    read_only(env, f"{TV}/Wire/mod/sub")
    folder = read_only(env, f"{TV}/Wire/mod")
    env.backup(a)
    os.chmod(folder, 0o755)
    os.chmod(folder / "sub", 0o755)
    env.nas.delete(f"{TV}/Wire")
    env.drives.dock(a)

    r = env.run("prune", "BK-6A", answers="y")

    assert r.code == 0, r.out
    assert not a.exists("tv/Wire")


# restore.sh


def test_restore_lists_gone_units_with_the_command_to_restore_them(env):
    (a,) = setup(env)
    env.backup(a)
    env.nas.delete(f"{TV}/Wire")
    env.backup(a)

    code, out = restore(env, a, "--run")

    assert code == 0, out
    assert not env.nas.path(f"{TV}/Wire").exists()
    assert "== tv/Wire" not in out
    after = out.split("-- tv/Wire: not restored: gone on the NAS\n", 1)[1]
    assert after.startswith("     by hand: ") and "/tv/Wire/' '" in after


def test_restore_stale_takes_units_without_a_record(env):
    a, _ = setup(env, drives=("BK-6A", "BK-6B"))
    env.backup(a)
    drop_record(a, "tv/Wire")
    env.ok("move", "set", "tv/Wire", "--to", "BK-6B")
    env.backup(a)
    env.nas.delete(f"{TV}/Wire")

    code, out = restore(env, a, "--run", "--stale")

    assert code == 0, out
    assert "== tv/Wire (no record)" in out
    assert env.nas.path(f"{TV}/Wire/S01E01.mkv").exists()


def test_restore_says_nothing_about_home_units_never_copied_here(env):
    (a,) = setup(env)
    env.backup(a)
    env.nas.add_show(TV, "New", episodes=1, size=500)
    env.backup(a, "y", "--skip", "tv/New")

    code, out = restore(env, a)

    assert code == 0
    assert "tv/New" not in out


def test_restore_fails_if_a_recorded_units_data_is_missing(env):
    (a,) = setup(env)
    env.backup(a)
    shutil.rmtree(a.path("tv/Wire"))

    code, out = restore(env, a, "--run")

    assert code == 1
    assert "!! tv/Wire: has a record, but its data isn't on the drive" in out


def test_restore_by_hand_commands_are_shell_quoted(env):
    (a,) = setup(env, {"It's $(x)": 1000})
    env.backup(a)
    drop_record(a, "tv/It's $(x)")

    _, out = restore(env, a, "--run")

    command = next(x for x in out.splitlines() if "by hand:" in x).split(": ", 1)[1]
    shutil.rmtree(env.nas.path(f"{TV}/It's $(x)"))
    assert os.system(command) == 0
    assert env.nas.path(f"{TV}/It's $(x)/S01E01.mkv").exists()


# verify


def unreadable_on(drive, rel="tv/Wire/S01E01.mkv"):
    os.chmod(drive.path(rel), 0)


@not_root
def test_a_failed_recopy_stays_incomplete_and_fails(env, monkeypatch):
    (a,) = setup(env)
    env.backup(a)
    unreadable_on(a)
    env.drives.dock(a)
    error = "rsync: [receiver] write failed: Input/output error (5)"
    monkeypatch.setattr(execute, "run_rsync", lambda *x: (11, error))

    r = env.run("verify", answers="y")

    assert r.code == 1
    assert "Copied again" not in r.out and "Input/output error" in r.out
    assert env.record(a, "tv/Wire").result == "in-progress"


@not_root
def test_a_recopy_keeps_synced_and_the_result(env):
    (a,) = setup(env)
    env.backup(a)
    before = env.record(a, "tv/Wire")
    unreadable_on(a)
    env.drives.dock(a)

    r = env.run("verify", answers="y")

    assert r.code == 0 and "Copied again." in r.out
    after = env.record(a, "tv/Wire")
    assert (after.synced, after.result) == (before.synced, "ok")
    assert "match the NAS" in env.ok("verify").out


@not_root
def test_verify_without_a_terminal_saves_what_it_found(env):
    (a,) = setup(env)
    env.backup(a)
    unreadable_on(a)
    env.drives.dock(a)

    r = env.run("verify", interactive=False)

    assert r.code == 1
    entry = env.registry()["drives"]["BK-6A"]
    assert entry["read_errors"] == 1 and entry["last_verify"]
    assert "tv/Wire/S01E01.mkv" in last_log(env, "verify-BK-6A")


@not_root
def test_verify_names_nas_files_it_couldnt_read(env):
    (a,) = setup(env)
    env.backup(a)
    env.drives.dock(a)
    os.chmod(env.nas.path(f"{TV}/Wire/S01E01.mkv"), 0)

    out = env.run("verify").out

    os.chmod(env.nas.path(f"{TV}/Wire/S01E01.mkv"), 0o644)
    assert "match the NAS" not in out
    assert "tv/Wire/S01E01.mkv: Permission denied" in out


def test_verify_names_rules_it_skipped(env):
    (a,) = setup(env)
    env.backup(a)
    env.drives.dock(a)
    env.nas.remove_marker(TV)

    out = env.run("verify").out

    assert "match the NAS" not in out and "rule tv: marker missing" in out


# Runs


@pytest.mark.parametrize("name", ["A B", "C\x85D"])
def test_records_with_unicode_line_breaks_can_be_read_again(name):
    recs = {f"tv/{name}": records.Record(None, None, "in-progress")}
    assert records.parse(records.dump(recs)) == recs


@not_root
def test_a_run_with_an_unreadable_source_isnt_complete(env):
    (a,) = setup(env)
    env.backup(a)
    before = env.registry()["drives"]["BK-6A"]["last_complete_run"]
    os.chmod(env.nas.path(TV), 0o111)

    r = env.backup(a)

    os.chmod(env.nas.path(TV), 0o755)
    entry = env.registry()["drives"]["BK-6A"]
    assert "rule tv: can't be read on the NAS" in r.out
    assert entry["last_complete_run"] == before and "rule tv" in entry["left_out"]


@not_root
@pytest.mark.parametrize("busy", [False, True])
def test_a_run_with_an_unreadable_folder_on_the_drive_fails(env, busy):
    env.nas.add(f"{TV}/Wire/sub/x.mkv", size=10)
    (a,) = setup(env)
    env.backup(a)
    before = env.registry()["drives"]["BK-6A"]["last_complete_run"]
    os.chmod(a.path("tv/Wire/sub"), 0)
    if busy:
        env.nas.add(f"{TV}/Wire/new.mkv", size=10)
    env.check_loss = False  # the harness can't read it either

    r = env.backup(a)

    entry = env.registry()["drives"]["BK-6A"]
    assert r.code == 1
    assert entry["last_complete_run"] == before and "tv/Wire" in entry["left_out"]
    assert env.record(a, "tv/Wire").result == "errors"


@not_root
def test_a_unit_unreadable_on_its_home_no_longer_releases_stale_copies(env):
    a, b = setup(env, drives=("BK-6A", "BK-6B"))
    env.backup(a)
    env.ok("move", "set", "tv/Wire", "--to", "BK-6B")
    env.backup(b)
    synced = env.record(b, "tv/Wire").synced
    os.chmod(b.path("tv/Wire"), 0)
    env.check_loss = False

    assert env.backup(b).code == 1

    rec = env.record(b, "tv/Wire")
    assert (rec.result, rec.synced) == ("errors", synced)
    env.drives.dock(a)
    out = env.run("prune", "BK-6A", answers="y").out
    assert "synced with errors" in out and a.exists("tv/Wire/S01E01.mkv")


def test_a_file_replaced_by_a_folder_is_among_the_deletions(env):
    env.nas.add(f"{TV}/Wire/foo", size=10)
    (a,) = setup(env)
    env.backup(a)
    env.nas.delete(f"{TV}/Wire/foo")
    env.nas.add(f"{TV}/Wire/foo/inner", size=5)

    out = env.backup(a).out

    assert "- foo    replaced by another type" in out.split("Deletions on BK-6A", 1)[1]


def test_data_already_on_an_undocked_drive_isnt_counted_again(env):
    env.nas.add_show(TV, "Old", episodes=2, size=50_000)
    env.nas.add_show(TV, "New", episodes=2, size=30_000)
    env.nas.mark(TV)
    env.nas.add("x/q/f", size=5)
    env.nas.mark("x")
    env.config(
        rules=[pin("tv", TV, "BK-6B"), pin("x", "x", "BK-6A")],
        drives={"BK-6A": "10%", "BK-6B": "10%"},
    )
    env.ok("init")
    a = env.register("BK-6A")
    b = env.drives.new("BK-6B")
    shutil.copytree(env.nas.path(f"{TV}/Old"), b.path("tv/Old"))
    env.drives.dock(b)
    env.ok("drive", "register", "BK-6B")
    env.drives.undock(b)

    env.backup(a)

    assert env.home("tv/New") == "BK-6B"


def test_a_symlink_that_vanishes_during_the_scan_is_a_scan_error(env, monkeypatch):
    (a,) = setup(env)
    env.backup(a)
    env.nas.path(f"{TV}/Wire/link").symlink_to("S01E01.mkv")

    real = scan._entry

    def vanished(st, path):  # between its lstat and its readlink
        if path.endswith("/link"):
            raise FileNotFoundError(2, "No such file or directory", path)
        return real(st, path)

    monkeypatch.setattr(scan, "_entry", vanished)

    r = env.backup(a)

    assert r.code == 0 and "Wire/link" in r.out


# prune


def test_a_folder_replaced_by_a_file_can_be_pruned(env):
    (a,) = setup(env)
    env.backup(a)
    env.nas.delete(f"{TV}/Wire")
    env.nas.add(f"{TV}/Wire", size=50)
    env.drives.dock(a)

    r = env.run("prune", "BK-6A", answers="y")

    assert r.code == 0 and "tv/Wire: deleted" in r.out
    assert env.ok("run", answers="y")
    assert a.path("tv/Wire").is_file()


@not_root
def test_prune_holds_a_unit_it_cant_read_on_the_drive(env):
    (a,) = setup(env)
    env.backup(a)
    env.nas.delete(f"{TV}/Wire")
    os.chmod(a.path("tv/Wire"), 0)
    env.drives.dock(a)
    env.check_loss = False

    r = env.run("prune", "BK-6A", answers="y")

    assert r.code == 0, r.out
    assert "can't be read on the drive" in r.out and "Nothing to prune" in r.out
    assert a.exists("tv/Wire") and env.record(a, "tv/Wire")
    # Still gone on the NAS: the second pass doesn't bring it back either.
    assert "== tv/Wire" not in restore(env, a, "--stale")[1]


def test_prune_of_loose_files_leaves_excluded_names(env):
    a, b = setup(env, drives=("BK-6A", "BK-6B"))
    env.backup(a)
    a.path("tv/.DS_Store").write_bytes(b"x")
    env.ok("move", "set", "tv/(files)", "--to", "BK-6B")
    env.backup(b)
    env.drives.dock(a)

    env.ok("prune", "BK-6A", answers="y")

    assert a.exists("tv/.DS_Store") and not a.exists("tv/.backup-source")


def test_prunes_warning_and_log(env):
    a, b = setup(env, drives=("BK-6A", "BK-6B"))
    env.backup(a)
    env.ok("move", "set", "tv/Lost", "--to", "BK-6B")
    env.backup(b)
    env.nas.rename(f"{TV}/Wire", f"{TV}/The Wire")
    env.drives.dock(a)

    out = env.run("prune", "BK-6A", answers="n").out

    warning = "WARNING: 1 unit: 2 files, 9.8 KiB exist on no other drive\n"
    assert warning in out and "also on the NAS" in out
    log = last_log(env, "prune-BK-6A")
    assert warning in log and "answered n" in log


def test_a_failing_prune_stops_cleanly_and_keeps_the_entry(env, monkeypatch):
    (a,) = setup(env)
    env.backup(a)
    env.nas.delete(f"{TV}/Wire")
    env.drives.dock(a)
    import baruch.commands as commands

    def fail(*args):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(commands, "remove_unit", fail)

    r = env.run("prune", "BK-6A", answers="y")

    assert r.code == 1 and "Input/output error" in r.out
    assert env.home("tv/Wire") == "BK-6A"  # its data is still there: still gone


# status, forget


def test_a_unit_placed_by_move_set_is_copy_pending(env):
    (a,) = setup(env, {"Big": 95_000})
    env.backup(a)
    assert "tv/Big: unplaced" in env.ok("status").out
    env.ok("move", "set", "tv/Big", "--to", "BK-6A")

    assert "tv/Big: copy pending (home BK-6A)" in env.ok("status").out


def test_status_names_the_prune_for_gone_units(env):
    (a,) = setup(env)
    env.backup(a)
    env.nas.delete(f"{TV}/Wire")
    env.backup(a)

    out = env.ok("status").out

    assert "tv/Wire: gone; `baruch prune BK-6A` removes its data" in out


def test_forget_without_a_cache_doesnt_claim_to_know(env):
    (a,) = setup(env)
    env.backup(a)
    (env.state_dir / "cache" / "BK-6A.json").unlink()

    out = env.run("drive", "forget", "BK-6A", answers="n").out

    assert "No unit would be left" not in out
    assert "doesn't know what's on BK-6A" in out and "tv/Wire" in out


def test_status_drops_a_forgotten_drives_stale_data(env):
    (a,) = setup(env)
    env.backup(a)
    env.nas.delete(f"{TV}/Wire")
    env.backup(a)
    env.ok("drive", "forget", "BK-6A", answers="y")

    assert "as of its last run or prune" not in env.ok("status").out


# Configuration and errors


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ({"exclude": "tmp"}, "exclude must be a list"),
        ({"exclude": ["Downloads/tmp"]}, "never matches"),
        ("foo", "expected one line per setting"),
    ],
)
def test_bad_settings_are_refused(env, settings, message):
    setup(env)
    edit_config(env, lambda doc: doc.update(settings=settings))

    r = env.run("config", "check")

    assert r.code == 2 and message in r.out


def test_drive_names_are_restricted(env):
    setup(env)
    env.drives.dock(env.drives.new("new"))

    assert "drive names may only use" in env.run("drive", "register", "a/b").out
    edit_config(env, lambda doc: doc["drives"].update({"a/b": {"reserve": "10%"}}))
    assert "names may only use" in env.run("config", "check").out


def test_a_missing_rsync_is_a_message(env, monkeypatch):
    (a,) = setup(env)
    env.drives.dock(a)

    def missing():
        raise FileNotFoundError("rsync not found: install it")

    monkeypatch.setattr(env.host, "rsync", missing)

    r = env.run("run", answers="y")

    assert r.code == 1 and "rsync not found" in r.out


def test_a_drive_unplugged_during_verify_is_a_message(env, monkeypatch):
    (a,) = setup(env)
    env.backup(a)
    env.drives.dock(a)
    import baruch.commands as commands

    monkeypatch.setattr(commands, "_hash", lambda *x: env.drives.undock_all() or "")

    r = env.run("verify")

    assert r.code == 1 and "no longer mounted" in r.out
    assert env.registry()["drives"]["BK-6A"]["last_verify"] is None


def test_the_loss_check_knows_a_single_file_only_here(env):
    """Found by fuzzing: it only knew "2 files only here"."""
    (a,) = setup(env)
    env.nas.add_show(TV, "Fargo", episodes=1, size=3000)
    env.backup(a)
    env.nas.delete(f"{TV}/Fargo")
    env.drives.dock(a)

    assert "1 file only here" in env.ok("prune", "BK-6A", answers="y").out
