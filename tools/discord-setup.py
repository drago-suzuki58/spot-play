"""DiscordにスラッシュコマンドとInteractions Endpoint URLを登録する。

使い方（リポジトリ直下で）:
  set -a; source .env; set +a
  AWS_PROFILE=<admin-profile> uv run tools/discord-setup.py

Bot TokenはParameter Storeから読み、表示しない。Endpoint URLはTerraformの出力を使う。
URLの登録時にDiscordがエンドポイントへ検証リクエストを送るため、先にterraform applyしておくこと。
"""

import os
import subprocess
import sys
from pathlib import Path

import boto3

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lambdas" / "discord"))

import discord_api
from commands import COMMANDS

BOT_TOKEN_PARAMETER = "/spot-play/discord/bot_token"


def terraform_output(name: str) -> str:
    return subprocess.run(
        ["terraform", f"-chdir={ROOT / 'terraform'}", "output", "-raw", name],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def main() -> None:
    application_id = os.environ["TF_VAR_discord_application_id"]
    guild_id = os.environ["TF_VAR_discord_guild_id"]
    region = terraform_output("region")
    endpoint_url = terraform_output("discord_function_url")
    token = boto3.client("ssm", region_name=region).get_parameter(
        Name=BOT_TOKEN_PARAMETER, WithDecryption=True
    )["Parameter"]["Value"]

    registered = discord_api.request(
        "PUT", f"/applications/{application_id}/guilds/{guild_id}/commands", COMMANDS, token
    )
    print("registered commands:", ", ".join(c["name"] for c in registered))

    discord_api.request(
        "PATCH", "/applications/@me", {"interactions_endpoint_url": endpoint_url}, token
    )
    print("interactions endpoint:", endpoint_url)


if __name__ == "__main__":
    main()
