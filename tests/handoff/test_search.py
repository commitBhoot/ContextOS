from contextos.handoff import cli, search

HEAD = "## Part {} | {} | 2026-01-01T00:00:00Z"


def _history(tmp_path, parts):
    path = tmp_path / "history.md"
    path.write_text("\n\n".join(HEAD.format(n, k) + "\n\n" + b for n, (k, b) in enumerate(parts, 1)),
                    encoding="utf-8")
    return str(path)


def test_users_words_and_newer_parts_rank_first(tmp_path):
    path = _history(tmp_path, [("tool_result", "the importer database is mysql"),
                               ("human", "use sqlite for the importer database"),
                               ("assistant", "unrelated chatter about colours")])
    assert [n for n, _, _ in search.search(path, "which importer database?", 2)] == [2, 1]


def test_index_is_incremental_and_follows_the_history(tmp_path):
    parts = [("human", "alpha task"), ("assistant", "beta result")]
    path = _history(tmp_path, parts)
    assert search.update(path) == 2 and search.update(path) == 0
    path = _history(tmp_path, parts + [("human", "gamma task")])
    assert search.update(path) == 1
    path = _history(tmp_path, [("human", "delta only")])
    search.update(path)
    assert search.search(path, "gamma beta") == []
    assert search.search(path, "delta")[0][0] == 1


def test_long_part_returns_the_matching_window(tmp_path):
    body = "filler line\n" * 600 + "the port is 8443\n" + "filler line\n" * 600
    (_, _, text), = search.search(_history(tmp_path, [("assistant", body)]), "port")
    assert "8443" in text and len(text) <= 1500


def test_order_and_cli(tmp_path, capsys):
    assert search.edge_order([1, 2, 3, 4, 5]) == [1, 3, 5, 4, 2]
    path = _history(tmp_path, [("human", 'say "quoted" words OR NOT (x)')])
    assert cli.main(["search", "--history", path, 'quoted" OR (']) == 0
    assert "## Part 1 | human" in capsys.readouterr().out
    assert cli.main(["search", "--history", path + ".none", "x"]) == 2
