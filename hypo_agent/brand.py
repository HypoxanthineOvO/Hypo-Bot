"""Public application names."""

APP_NAME = "Hypo-Bot"
CLI_NAME = "hypo-bot"
CONFIG_FILENAME = "hypo-bot.yaml"
LEGACY_CONFIG_FILENAME = "hypo-agent.yaml"
CONFIG_FILENAMES = (CONFIG_FILENAME, LEGACY_CONFIG_FILENAME)


def profile_path(directory):
    return next((directory / name for name in CONFIG_FILENAMES if (directory / name).is_file()),
                directory / CONFIG_FILENAME)
