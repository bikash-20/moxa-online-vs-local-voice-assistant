"""Unit tests for Moxa VS Code Coding AGI module and voice routing."""

from __future__ import annotations

import shutil

import pytest

from moxa_persona.server import moxa_brain, vscode_coder


@pytest.mark.parametrize(
    ("raw", "lang", "topic", "want_name", "want_lang"),
    [
        ("binary search dot cpp", "", "", "binary_search.cpp", "C++"),
        ("main dot c plus plus", "", "", "main.cpp", "C++"),
        ("app dot py", "", "", "app.py", "Python"),
        ("quick sort", "java", "", "QuickSort.java", "Java"),
        ("calculator dot java", "", "", "Calculator.java", "Java"),
        ("merge_sort.cpp", "", "", "merge_sort.cpp", "C++"),
        ("", "python", "binary search tree", "binary_search_tree.py", "Python"),
        ("", "cpp", "Dijkstra shortest path", "Dijkstra_shortest_path.cpp", "C++"),
        ("", "java", "linked list", "LinkedList.java", "Java"),
    ],
)
def test_normalize_filename(raw, lang, topic, want_name, want_lang):
    got_name, got_lang = vscode_coder.normalize_filename(
        raw, language=lang, topic=topic
    )
    assert got_name == want_name
    assert got_lang == want_lang


def test_vscode_create_folder_files_and_run_all_three_languages(tmp_path, monkeypatch):
    monkeypatch.setenv("MOXA_CODE_WORKSPACE", str(tmp_path))
    state: dict[str, str] = {}

    def fake_kv(key: str, value: str | None = None):
        if value is not None:
            state[key] = value
            return value
        return state.get(key)

    opened_calls: list[tuple] = []
    monkeypatch.setattr(vscode_coder, "_kv", fake_kv)
    monkeypatch.setattr(
        vscode_coder,
        "_open_in_vscode",
        lambda folder=None, file_path=None: (
            opened_calls.append((folder, file_path)) or True
        ),
    )

    res_folder = vscode_coder.run(
        "vscode_create_folder", {"name": "DSA"}, "create folder DSA"
    )
    assert "DSA" in res_folder
    assert (tmp_path / "DSA").is_dir()

    # Create starter .py, .cpp, .java and verify they compile & run cleanly!
    for fname in ("hello.py", "hello.cpp", "HelloWorld.java"):
        res = vscode_coder.run(
            "vscode_create_file", {"filename": fname}, f"create {fname}"
        )
        assert fname in res
        assert (tmp_path / "DSA" / fname).is_file()

    out_py = vscode_coder.run(
        "vscode_run_file", {"filename": "hello.py"}, "run hello.py"
    )
    assert "ran cleanly" in out_py
    assert "Hello from Moxa Python!" in out_py

    if shutil.which("clang++") or shutil.which("g++"):
        out_cpp = vscode_coder.run(
            "vscode_run_file", {"filename": "hello.cpp"}, "run hello.cpp"
        )
        assert "compiled and ran cleanly" in out_cpp
        assert "Hello from Moxa C++!" in out_cpp

    if shutil.which("javac") and shutil.which("java"):
        out_java = vscode_coder.run(
            "vscode_run_file", {"filename": "HelloWorld.java"}, "run HelloWorld.java"
        )
        assert "compiled and ran cleanly" in out_java
        assert "Hello from Moxa Java!" in out_java

    # Security guard: refuse dotfiles / secret files
    blocked = vscode_coder.run(
        "vscode_create_file", {"filename": ".env"}, "create .env"
    )
    assert "won't create" in blocked or "Refused" in blocked


@pytest.mark.parametrize(
    ("phrase", "want_tool", "want_subset"),
    [
        ("open vs code", "vscode_open", {}),
        ("Okay, open VS Code.", "vscode_open", {"folder": ""}),
        ("open visual studio code", "vscode_open", {}),
        ("open DSA in vs code", "vscode_open", {"folder": "DSA"}),
        ("open Coding folder in vs code", "vscode_open", {"folder": "Coding folder"}),
        (
            "create a folder called Algorithms",
            "vscode_create_folder",
            {"name": "Algorithms"},
        ),
        (
            "create folder name Graphs",
            "vscode_create_folder",
            {"name": "Graphs"},
        ),
        (
            "open vs code and create a folder called DSA",
            "vscode_create_folder",
            {"name": "DSA", "open_in_vscode": True},
        ),
        (
            "create a file called main.cpp",
            "vscode_create_file",
            {"filename": "main.cpp"},
        ),
        (
            "create a file called binary search dot cpp and write binary search",
            "vscode_create_file",
            {"filename": "binary search dot cpp", "topic": "binary search"},
        ),
        (
            "create a java file called QuickSort and write quick sort",
            "vscode_create_file",
            {"language": "java", "filename": "QuickSort", "topic": "quick sort"},
        ),
        (
            "create app.py and write fibonacci sequence",
            "vscode_create_file",
            {"filename": "app.py", "topic": "fibonacci sequence"},
        ),
        (
            "write a python program for merge sort",
            "vscode_write_code",
            {"language": "python", "topic": "merge sort"},
        ),
        (
            "write dijkstra algorithm in cpp",
            "vscode_write_code",
            {"language": "cpp", "topic": "dijkstra algorithm"},
        ),
        (
            "write linked list in java",
            "vscode_write_code",
            {"language": "java", "topic": "linked list"},
        ),
        (
            "write binary search in this file",
            "vscode_write_code",
            {"topic": "binary search", "filename": ""},
        ),
        (
            "update this file to add unit tests",
            "vscode_write_code",
            {"mode": "update", "topic": "add unit tests"},
        ),
        ("run this code", "vscode_run_file", {"filename": ""}),
        ("compile and run main.cpp", "vscode_run_file", {"filename": "main.cpp"}),
        ("list files in vs code", "vscode_list_files", {}),
        ("delete file main.cpp", "vscode_delete_file", {"filename": "main.cpp"}),
        ("delete main.cpp", "vscode_delete_file", {"filename": "main.cpp"}),
        (
            "Okay, delete main.cpp file.",
            "vscode_delete_file",
            {"filename": "main.cpp"},
        ),
        (
            "delete binary search file",
            "vscode_delete_file",
            {"filename": "binary search"},
        ),
        (
            "delete binary search dot cpp from DSA",
            "vscode_delete_file",
            {"filename": "binary search dot cpp", "folder": "DSA"},
        ),
        ("delete this file", "vscode_delete_file", {"filename": ""}),
        ("delete folder DSA", "vscode_delete_folder", {"name": "DSA"}),
        ("delete the DSA folder", "vscode_delete_folder", {"name": "DSA"}),
        ("Okay, delete DSA folder.", "vscode_delete_folder", {"name": "DSA"}),
        (
            "Hey Moxa, please delete my DSA folder!",
            "vscode_delete_folder",
            {"name": "DSA"},
        ),
        ("delete this folder", "vscode_delete_folder", {"name": ""}),
    ],
)
def test_instant_vscode_voice_routing(monkeypatch, phrase, want_tool, want_subset):
    captured: list[tuple[str, dict]] = []

    def fake_run(conv, name, args, said=""):
        captured.append((name, args))
        return f"OK:{name}"

    monkeypatch.setattr(moxa_brain, "_run_tool", fake_run)
    out = moxa_brain._instant("test", phrase)
    assert out == f"OK:{want_tool}", (phrase, out, captured)
    got_tool, got_args = captured[0]
    assert got_tool == want_tool
    for k, v in want_subset.items():
        assert got_args.get(k) == v, (phrase, k, got_args)


def test_compound_open_folder_create_file_and_write(monkeypatch):
    calls: list[tuple[str, dict]] = []

    def fake_coder_run(name, args, said):
        calls.append((name, args))
        return f"DONE:{name}"

    monkeypatch.setattr(vscode_coder, "run", fake_coder_run)
    out = moxa_brain._instant(
        "test",
        "open vs code and create a folder called DSA "
        "and create merge_sort.cpp and write merge sort",
    )
    assert out == "DONE:vscode_create_folder DONE:vscode_create_file"
    assert calls[0][0] == "vscode_create_folder"
    assert calls[0][1]["name"] == "DSA"
    assert calls[1][0] == "vscode_create_file"
    assert calls[1][1]["filename"] == "merge_sort.cpp"
    assert calls[1][1]["topic"] == "merge sort"


def test_email_writing_not_hijacked_by_coding_rules(monkeypatch):
    monkeypatch.setattr(moxa_brain, "_run_tool", lambda *a, **kw: "SHOULD_NOT_RUN")
    assert moxa_brain._instant("test", "write an email to John in English") is None
    assert moxa_brain._instant("test", "write a message in whatsapp") is None


def test_delete_file_and_folder_confirmation_flow(tmp_path, monkeypatch):
    monkeypatch.setenv("MOXA_CODE_WORKSPACE", str(tmp_path))
    state: dict[str, str] = {}

    def fake_kv(key: str, value: str | None = None):
        if value is not None:
            state[key] = value
            return value
        return state.get(key)

    def fake_trash(target):
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()
        return "Trash"

    monkeypatch.setattr(vscode_coder, "_kv", fake_kv)
    monkeypatch.setattr(vscode_coder, "_open_in_vscode", lambda **kw: True)
    monkeypatch.setattr(vscode_coder, "_move_to_trash", fake_trash)
    moxa_brain._DRAFTS.clear()

    # Create folder + file
    vscode_coder.run(
        "vscode_create_folder", {"name": "TempProj"}, "create folder TempProj"
    )
    vscode_coder.run("vscode_create_file", {"filename": "demo.cpp"}, "create demo.cpp")
    f_path = tmp_path / "TempProj" / "demo.cpp"
    assert f_path.is_file()

    # Step 1: Request delete -> asks confirmation, file still exists
    prompt, pending = moxa_brain.reply(
        "del_test", [{"role": "user", "content": "delete file demo.cpp"}]
    )
    assert pending is True
    assert "demo.cpp" in prompt and "Trash" in prompt
    assert f_path.is_file()

    # Step 2a: Cancel -> keeps file intact
    cancelled, pending = moxa_brain.reply(
        "del_test", [{"role": "user", "content": "cancel"}]
    )
    assert pending is False
    assert "cancelled" in cancelled.lower()
    assert f_path.is_file()

    # Step 2b: Ask again & confirm with "delete it" -> deletes file
    _, pending = moxa_brain.reply(
        "del_test", [{"role": "user", "content": "delete demo.cpp"}]
    )
    assert pending is True
    done, pending = moxa_brain.reply(
        "del_test", [{"role": "user", "content": "delete it"}]
    )
    assert pending is False
    assert "demo.cpp" in done and "Trash" in done
    assert not f_path.exists()

    # Step 3: Delete folder with "yes" confirmation
    prompt_dir, pending = moxa_brain.reply(
        "del_test", [{"role": "user", "content": "delete folder TempProj"}]
    )
    assert pending is True
    assert "TempProj" in prompt_dir
    done_dir, pending = moxa_brain.reply(
        "del_test", [{"role": "user", "content": "yes"}]
    )
    assert pending is False
    assert "TempProj" in done_dir
    assert not (tmp_path / "TempProj").exists()

    # Safety: refuse deleting workspace root itself
    state["vscode_active_folder"] = str(tmp_path)
    root_res = vscode_coder.run(
        "vscode_delete_folder", {"name": ""}, "delete this folder"
    )
    assert "protected" in root_res.lower()
    assert tmp_path.is_dir()


def test_plain_open_vscode_does_not_reopen_stale_subfolder(tmp_path, monkeypatch):
    monkeypatch.setenv("MOXA_CODE_WORKSPACE", str(tmp_path))
    dsa = tmp_path / "dsa"
    dsa.mkdir()
    state: dict[str, str] = {"vscode_active_folder": str(dsa)}

    def fake_kv(key: str, value: str | None = None):
        if value is not None:
            state[key] = value
            return value
        return state.get(key)

    opened_calls: list[tuple] = []
    monkeypatch.setattr(vscode_coder, "_kv", fake_kv)
    monkeypatch.setattr(
        vscode_coder,
        "_open_in_vscode",
        lambda folder=None, file_path=None: (
            opened_calls.append((folder, file_path)) or True
        ),
    )

    # Plain "Open VS Code." must NOT force-open the stale ~/Coding/dsa folder
    res_plain = vscode_coder.run("vscode_open", {"folder": ""}, "Open VS Code.")
    assert res_plain == "Opened Visual Studio Code."
    assert opened_calls[-1] == (None, None)

    # Explicit "open DSA in VS Code" still opens the exact DSA folder
    res_dsa = vscode_coder.run("vscode_open", {"folder": "DSA"}, "open DSA in VS Code")
    assert "dsa" in res_dsa.lower()
    assert opened_calls[-1] == (dsa.resolve(), None)

    # Explicit "open Coding folder in VS Code" resolves to workspace root
    res_root = vscode_coder.run(
        "vscode_open", {"folder": "Coding folder"}, "open Coding folder in VS Code"
    )
    assert opened_calls[-1] == (tmp_path.resolve(), None)
    assert tmp_path.name in res_root


def test_conversational_delete_with_comma_and_natural_yes(tmp_path, monkeypatch):
    monkeypatch.setenv("MOXA_CODE_WORKSPACE", str(tmp_path))
    dsa = tmp_path / "dsa"
    dsa.mkdir()
    f = dsa / "binary_search.cpp"
    f.write_text("int main(){return 0;}\n", encoding="utf-8")
    state: dict[str, str] = {"vscode_active_folder": str(tmp_path)}

    def fake_kv(key: str, value: str | None = None):
        if value is not None:
            state[key] = value
            return value
        return state.get(key)

    def fake_trash(target):
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()
        return "Trash"

    monkeypatch.setattr(vscode_coder, "_kv", fake_kv)
    monkeypatch.setattr(vscode_coder, "_move_to_trash", fake_trash)
    moxa_brain._DRAFTS.clear()

    # Exact user transcript: "Okay, delete DSA folder." -> "Yes, delete it."
    prompt, pending = moxa_brain.reply(
        "voice_del", [{"role": "user", "content": "Okay, delete DSA folder."}]
    )
    assert pending is True
    assert "dsa" in prompt.lower() and "Trash" in prompt
    assert dsa.is_dir()

    done, pending = moxa_brain.reply(
        "voice_del", [{"role": "user", "content": "Yes, delete it."}]
    )
    assert pending is False
    assert "Moved folder dsa to Trash." == done
    assert not dsa.exists()

    # Short bare delete without saying "folder" or "file": "Delete binary search"
    lab = tmp_path / "Lab"
    lab.mkdir()
    bs = lab / "binary_search.cpp"
    bs.write_text("// test\n", encoding="utf-8")
    prompt_f, pending_f = moxa_brain.reply(
        "voice_del", [{"role": "user", "content": "Okay, delete binary search."}]
    )
    assert pending_f is True
    assert "binary_search.cpp" in prompt_f
    done_f, pending_f = moxa_brain.reply(
        "voice_del", [{"role": "user", "content": "Yes, go ahead and delete it."}]
    )
    assert pending_f is False
    assert "binary_search.cpp" in done_f and not bs.exists()

    # Short bare folder delete: "Delete Lab"
    prompt_d, pending_d = moxa_brain.reply(
        "voice_del", [{"role": "user", "content": "Delete Lab"}]
    )
    assert pending_d is True
    assert "Lab" in prompt_d
    done_d, pending_d = moxa_brain.reply(
        "voice_del", [{"role": "user", "content": "Yeah, delete the Lab folder."}]
    )
    assert pending_d is False
    assert not lab.exists()


@pytest.mark.parametrize(
    ("phrase", "want"),
    [
        ("yes", True),
        ("Yes, delete it.", True),
        ("Yes, please delete it.", True),
        ("Yeah delete the folder.", True),
        ("Yes, delete the DSA folder.", True),
        ("Yes, go ahead and delete it.", True),
        ("Okay, delete it now.", True),
        ("Go ahead and delete it.", True),
        ("Yes, send it.", True),
        ("haan bhej do", True),
        ("send it to Ravi instead", False),
        ("yes but change the subject", False),
        ("yes, wait, don't delete it", False),
        ("no, cancel", False),
        ("what did I write?", False),
    ],
)
def test_yes_confirmation_guardrails(phrase, want):
    assert bool(moxa_brain._YES.match(phrase)) is want
