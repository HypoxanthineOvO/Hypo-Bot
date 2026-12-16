from pathlib import Path
import yaml
from hypo_agent.config.models import JudgesConfig


def test_display_categories_are_named_but_not_selectable():
    config = JudgesConfig.model_validate(yaml.safe_load(Path("config/judges.yaml").read_text()))
    assert config.categories["untranscribed"] == "语音未转写"
    assert config.categories["unknown"] == "暂未判断"
    assert config.questions["matter"].options == ["chat", "question", "task", "booking", "idea"]
    assert not {"untranscribed", "unknown"} & set(config.questions["matter"].options)
