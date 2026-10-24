# spot-play

必要なときだけEC2 Spot上にゲームサーバーを起動し、停止時にワールドなどの状態をS3へ保存する、自分用のオンデマンドゲームサーバー基盤です。

現在はRunner、停止・保存の安全装置、DNSの自動更新まで実装しています。インスタンスの起動は `tools/dev-launch.sh` による手動起動、停止はSSM Run Commandで行います。Discordからの操作はまだありません。

## 仕組み

- Slotは `s3://<bucket>/slots/<slot>/` に置く、ゲーム1つ分の設定・スクリプト・データです。
- EC2は使い捨てです。起動時にRunnerがSlotを取得し、`setup.sh` → `restore.sh` → `start.sh` を実行します。
- 停止時はRunnerが `stop.sh` → `archive.sh` を実行し、`state.tar.zst` をS3へ上書きしてからインスタンスを終了（terminate）します。過去の世代はS3 Versioningで保持します。
- ゲーム固有の処理はすべてSlotのスクリプトに書きます。例は `examples/minecraft-java/` にあります。

停止し忘れやSpot中断に備えて、Runnerは次のように動きます。時間は `slot.json` の `lifecycle` で変更できます。

| 状況 | 動作 |
| --- | --- |
| 接続人数0人が `idle_minutes`（既定15分）続いた | 停止・保存する。人数は `players.sh` で取得し、スクリプトがない・人数が不明な場合は判定しない |
| 起動から `max_hours`（既定12時間）経過した | 停止・保存する |
| 稼働中、`checkpoint_minutes`（既定30分）ごと | `checkpoint.sh` があれば稼働したままstateを保存する |
| Spot中断の通知を受けた | 約100秒以内に停止・保存を試みる。間に合わなければ直前のcheckpointが残る |
| 起動（restore・start）に失敗した | stateを上書きせずに終了する |
| 保存に失敗した | 終了せず待機する。再度stopすると保存をやり直す。`max_hours` から1時間経つと保存せずに終了する |

### DNS

`ec2-dns-sync` Lambdaが、タグ `DnsName` を持つEC2の起動・終了に合わせてCloudflareのAレコード（TTLはタグ `DnsTtl`、既定60秒、プロキシなし）を作成・削除します。spot-playのインスタンスには `slot.json` の `dns` が設定されます。

- レコードのcommentに所有インスタンスを記録し、削除は所有者が一致する場合だけ行います。同じ名前で新しいインスタンスが起動していれば、古いインスタンスの終了でレコードは消えません。
- ec2-dns-syncが作成していない同名のAレコードがある場合は、上書きも削除もしません。
- spot-playに依存しないため、Terraformモジュール `terraform/modules/ec2-dns-sync` として他のプロジェクトのEC2にも使えます。

## 必要なもの

- AWSアカウントとAWS CLI（デフォルトVPCがあること）
- Terraform 1.10以上
- Python 3（ローカルのスクリプト実行用）
- Cloudflareで管理しているDNSゾーン

## 導入

1. Cloudflare APIトークン（権限: Zone / DNS / Edit、対象ゾーンのみ）を発行し、Parameter Storeに登録します。

   ```bash
   aws ssm put-parameter --type SecureString --name /ec2-dns-sync/cloudflare/api_token --value '<token>'
   ```

2. `.env.example` を `.env` にコピーし、`TF_VAR_cloudflare_zone_id` にゾーンIDを設定します。
3. Terraformを適用します。

   ```bash
   set -a; source .env; set +a
   cd terraform
   terraform init
   AWS_PROFILE=<admin-profile> terraform apply
   ```

S3バケット `spot-play-<account_id>`、RunnerのIAMロール、Launch Template、S3 Gateway Endpoint、ec2-dns-sync Lambdaなどが作られます。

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

`players.sh` からは、Runnerが用意する `sp-probe` で接続人数を取得できます。

```bash
sp-probe mcping <port>   # Minecraft Server List Ping
sp-probe a2s <port>      # Steam A2S_INFO
```

## Spot中断の模擬

AWS FISの実験テンプレートを用意しています。`ManagedBy=spot-play` タグを持つ稼働中のSpotインスタンスから1台を選び、2分後に中断します。対象を選べないため、インスタンスが1台だけのときに使ってください。

```bash
aws fis start-experiment --experiment-template-id "$(terraform -chdir=terraform output -raw fis_spot_interruption_template_id)"
```

## 開発

```bash
uv run pytest
uv run ruff check . && uv run ruff format --check .
```
