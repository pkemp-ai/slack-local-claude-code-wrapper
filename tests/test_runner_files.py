from slackagent.engines import uploadable_files


def test_uploadable_rejects_outside_agent_dir(tmp_path):
    agent = tmp_path / "agent"
    agent.mkdir()
    inside = agent / "workspace" / "brief.md"
    inside.parent.mkdir()
    inside.write_text("hi")
    outside = tmp_path / "evil.md"
    outside.write_text("nope")

    got = uploadable_files(
        (str(inside), str(outside), "/etc/passwd", str(agent / "missing.md")),
        agent,
    )
    assert got == [inside.resolve()]


def test_uploadable_resolves_relative_paths(tmp_path):
    (tmp_path / "workspace").mkdir()
    f = tmp_path / "workspace" / "x.md"
    f.write_text("data")
    got = uploadable_files(("workspace/x.md",), tmp_path)
    assert got == [f.resolve()]


def test_uploadable_blocks_symlink_escape(tmp_path):
    agent = tmp_path / "agent"
    agent.mkdir()
    secret = tmp_path / "secret.txt"
    secret.write_text("s3cr3t")
    link = agent / "innocent.md"
    link.symlink_to(secret)
    assert uploadable_files((str(link),), agent) == []


def test_uploadable_respects_limits(tmp_path):
    files = []
    for i in range(8):
        f = tmp_path / f"f{i}.md"
        f.write_text("x")
        files.append(str(f))
    assert len(uploadable_files(tuple(files), tmp_path, max_files=5)) == 5

    big = tmp_path / "big.bin"
    big.write_bytes(b"x" * 1000)
    assert uploadable_files((str(big),), tmp_path, max_bytes=100) == []
