import pytest

from hypo_agent.nodes.instructions import FILE_RULES
from hypo_agent.nodes.tool_notes import TOOL_NOTES
from hypo_agent.schema import NodeCard


@pytest.mark.parametrize("text", [FILE_RULES, TOOL_NOTES["archive.read"]], ids=["file-rules", "tool-note"])
def test_image_guidance_requires_reading_offloaded_images_before_answering(text):
    for phrase in (
        "archive.read(id=file_id)", "PNG、JPEG、GIF、WebP 图片（包括表情和视频封面）会直接进入视觉上下文", "image_not_loaded: true", "local_path",
        "[Resource offloaded to file://...]", "画面尚未进入视觉上下文", "才需查看对应路径",
        "有本地读文件工具时直接读取", "否则通过 worker.spawn 读取或如实说明无法加载",
        "未看到实际画面前", "严禁仅凭分辨率或其他元数据猜测内容或声称模糊看不清",
    ):
        assert phrase in text


@pytest.mark.parametrize("kind", ["director", "manager"])
def test_file_guidance_tries_preview_then_refetch_then_a_readonly_worker(ctx, kind):
    node = NodeCard(id="nd_test", name="测试", kind=kind, scope="测试")
    text = ctx.nodes.bootstrap(node).instructions
    steps = ["archive.read(id=file_id)", "查找来源渠道的补拉能力", "有权访问来源的只读执行器"]
    assert "inputs=[file_id]" in text
    positions = [text.index(step) for step in steps]
    assert positions == sorted(positions)


def test_chat_file_guidance_uses_preview_and_handoff(ctx):
    node = NodeCard(id="nd_test", name="测试", kind="chat", scope="测试")
    text = ctx.nodes.bootstrap(node).instructions
    assert "archive.read(id=file_id)" in text
    assert "附件读取失败时一并附上已知的 evt_id" in text
    assert "wechat.attachment.fetch" not in text


@pytest.mark.parametrize("kind", ["director", "manager", "chat"])
def test_group_prompt_uses_structured_route_and_respects_permissions(ctx, kind):
    node = NodeCard(id="nd_test", name="测试", kind=kind, scope="测试")
    text = ctx.nodes.bootstrap(node).instructions
    for rule in ("群聊发言权限", "授权的私聊", "tags.route.reason_code", "tags.chime_in"):
        assert rule in text
