# spot-play

必要なときだけEC2 Spot上にゲームサーバーを起動し、停止時にワールドなどの状態をS3へ保存する、自分用のオンデマンドゲームサーバー基盤です。

現在はPhase 1（Runner単体）まで実装しています。インスタンスの起動は `tools/dev-launch.sh` による手動起動、停止はSSM Run Commandで行います。Discordからの操作、DNSの自動更新、アイドル時の自動停止、checkpoint、Spot中断時の保存はまだありません。

## 仕組み

- Slotは `s3://<bucket>/slots/<slot>/` に置く、ゲーム1つ分の設定・スクリプト・データです。
- EC2は使い捨てです。起動時にRunnerがSlotを取得し、`setup.sh` → `restore.sh` → `start.sh` を実行します。
- 停止時はRunnerが `stop.sh` → `archive.sh` を実行し、`state.tar.zst` をS3へ上書きしてからインスタンスを終了（terminate）します。過去の世代はS3 Versioningで保持します。
- ゲーム固有の処理はすべてSlotのスクリプトに書きます。例は `examples/minecraft-java/` にあります。

起動から `max_hours`（既定12時間）が経つと自動で停止・保存します。

## 必要なもの

- AWSアカウントとAWS CLI（デフォルトVPCがあること）
- Terraform 1.10以上
- Python 3（ローカルのスクリプト実行用）

## 導入

```bash
cd terraform
terraform init
AWS_PROFILE=<admin-profile> terraform apply
```

S3バケット `spot-play-<account_id>`、RunnerのIAMロール、Launch Template、S3 Gateway Endpointが作られます。

## Slotの準備（Minecraft Java Editionの例）

```bash
B=$(terraform -chdir=terraform output -raw bucket)

# サーバー本体をbaseとして作る（Minecraft EULAへの同意が必要）
MINECRAFT_EULA=true examples/minecraft-java/make-vanilla-base.sh base.tar.zst

# 設定・スクリプト・baseを配置する
aws s3 cp --recursive examples/minecraft-java/slot/ "s3://$B/slots/minecraft-vanilla/"
aws s3 cp base.tar.zst "s3://$B/slots/minecraft-vanilla/base.tar.zst"
```

`make-vanilla-base.sh` が表示するJavaのバージョンを `slot.env` の `JAVA_VERSION` に設定してください。接続先のホスト名やインスタンスタイプは `slot.json` で変更できます。

既存のSlotへ `aws s3 sync --delete` を使わないでください。保存済みの `state.tar.zst` が削除されます。

## 起動と停止

```bash
# 起動（SG spot-play-<slot> を作成・同期してSpotインスタンスを起動する）
AWS_PROFILE=<admin-profile> tools/dev-launch.sh minecraft-vanilla

# 停止（保存してからterminateする）
aws ssm send-command --instance-ids <instance-id> --document-name AWS-RunShellScript \
  --parameters 'commands=["spot-play-runner stop --reason user"]'
```

`dev-launch.sh` が表示するPublic IPに接続します。保存せずに止める場合は `spot-play-runner stop --force` を使います。Runnerのログはインスタンス上で `journalctl -u spot-play-runner` で確認できます。

SGを削除する場合は `tools/dev-launch.sh --delete-sg <slot>` を実行します。

## Slotの書き方

`slot.json`・`slot.env`・スクリプトの書き方は `examples/minecraft-java/slot/` を参考にしてください。

## 開発

```bash
uv run pytest
uv run ruff check . && uv run ruff format --check .
```
