import base64
from pathlib import Path
import pytest
from hypo_agent.capability.files import register_files
from hypo_agent.schema import AgentError, CapCall, Label, new_id


def file_call(active_delivery):
    node, delivery = active_delivery
    return CapCall(id=new_id("cap"), trace_id=delivery.trace_id, dlv_id=delivery.id,
        from_node=node.id, capability_id="project.files.get", args={}, status="running",
        labels=[Label(info_class="project_file", node_id=node.id)])


@pytest.mark.parametrize("inline,expected,mime", [
    ({"text": "中文样例\n第二行\n"}, "中文样例\n第二行\n".encode(), "text/plain"),
    ({"content_base64": base64.b64encode(b"\x00\x01\xff").decode()}, b"\x00\x01\xff", "application/octet-stream"),
])
def test_inline_files_use_attachment_relative_paths(ctx, active_delivery, inline, expected, mime):
    call = file_call(active_delivery)
    result = register_files(ctx, call, {"files": [{"name": "样例附件", "size": 999, **inline}]})
    ref = ctx.store.files.require(result["files"][0]["id"])
    relative = Path(ref.path)
    assert not relative.is_absolute() and ".." not in relative.parts
    assert not ref.path.startswith(("files/", "/"))
    assert relative.parts[:2] == ("capability", call.capability_id)
    path = ctx.store.path / "files" / relative
    assert path.read_bytes() == expected
    assert ref.size == path.stat().st_size == len(expected)
    assert ref.mime == mime and ref.origin == call.id and ref.labels == call.labels


def test_existing_file_path_is_relative_to_files_and_copied(ctx, active_delivery):
    root = ctx.store.path / "files"
    incoming = root / "incoming"
    incoming.mkdir()
    source = incoming / "sample.bin"
    source.write_bytes(b"sample")
    result = register_files(ctx, file_call(active_delivery), {"files": [
        {"name": "sample.bin", "path": "incoming/sample.bin", "mime": "application/octet-stream"}]})
    ref = ctx.store.files.require(result["files"][0]["id"])
    assert (root / ref.path).read_bytes() == source.read_bytes()
    assert ref.path.startswith("capability/project.files.get/")
    assert (root / ref.path) != source and ref.size == source.stat().st_size


@pytest.mark.parametrize("path", ["", ".", "../outside", "/tmp/outside", "files/sample", "in/../sample"])
def test_non_relative_or_ambiguous_input_paths_rejected(ctx, active_delivery, path):
    with pytest.raises(AgentError, match="相对核心附件区"):
        register_files(ctx, file_call(active_delivery), {"files": [{"name": "错误路径", "path": path}]})
    assert ctx.store.files.list() == []


def test_attachment_symlink_cannot_escape_root(ctx, active_delivery, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("测试文件", encoding="utf-8")
    (ctx.store.path / "files" / "link.txt").symlink_to(outside)
    with pytest.raises(AgentError, match="只能引用核心附件区"):
        register_files(ctx, file_call(active_delivery), {"files": [{"name": "链接", "path": "link.txt"}]})


def test_capability_directory_cannot_escape(ctx, active_delivery):
    call = file_call(active_delivery)
    call.capability_id = "../outside"
    with pytest.raises(AgentError, match="自己的子目录"):
        register_files(ctx, call, {"files": [{"name": "样例", "text": "测试"}]})
