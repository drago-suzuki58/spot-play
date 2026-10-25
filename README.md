# spot-play

必要なときだけEC2 Spot上にゲームサーバーを起動し、停止時にワールドなどの状態をS3へ保存する、自分用のオンデマンドゲームサーバー基盤です。

Discordのスラッシュコマンドで、ゲームサーバーの起動・停止、状態・料金・稼働記録の確認、バックアップと復元ができます。起動の進捗や停止・保存の結果はDiscordに通知されます。

## 仕組み

- Slotは `s3://<bucket>/slots/<slot>/` に置く、ゲーム1つ分の設定・スクリプト・データです。
- EC2は使い捨てです。起動時にRunnerがSlotを取得し、`setup.sh` → `restore.sh` → `start.sh` を実行します。
- 停止時はRunnerが `stop.sh` → `archive.sh` を実行し、`state.tar.zst` をS3へ上書きしてからインスタンスを終了（terminate）します。過去の世代はS3 Versioningで保持します。
- ゲーム固有の処理はすべてSlotのスクリプトに書きます。例は `examples/minecraft-java/` と `examples/palworld/` にあります。
- Discordからの操作は `discord` Lambdaが受け付けます。Slotごとに1台だけ起動するよう `slots/<slot>/lock` で排他し、Security Group `spot-play-<slot>` を `slot.json` の `ports` に合わせて作成・同期します。
- Spotは `instance_types` の順に各AZで試し、すべて容量不足などで起動できず `allow_on_demand_fallback` が有効ならオンデマンドで起動します。

停止し忘れやSpot中断に備えて、Runnerは次のように動きます。時間は `slot.json` の `lifecycle` で変更できます。

| 状況 | 動作 |
| --- | --- |
| 接続人数0人が `idle_minutes`（既定15分）続いた | 停止・保存する。人数は `players.sh` で取得し、スクリプトがない・人数が不明な場合は判定しない |
| 起動の完了から `max_hours`（既定12時間）経過した | 停止・保存する |
| 稼働中、`checkpoint_minutes`（既定30分）ごと | `checkpoint.sh` があれば稼働したままstateを保存する |
| Spot中断の通知を受けた | 約100秒以内に停止・保存を試みる。間に合わなければ直前のcheckpointが残る |
| 起動（restore・start）に失敗した | stateを上書きせずに終了する |
| 保存に失敗した | 終了せず待機する。再度stopすると保存をやり直す。`max_hours` から1時間経つと保存せずに終了する |

### S3の構成

| 場所 | 内容 | 書き込む主体 |
| --- | --- | --- |
| `slots/<slot>/` | `slot.json`・`slot.env`・`scripts/`・`base.tar.zst`（人間が配置）、`state.tar.zst`（保存されたワールドなど）、`lock`（起動中・復元中だけ存在） | 人間、Runner（state）、discord Lambda（lock、`/spot config`、`/spot restore`） |
| `backups/<slot>/<name>/state.tar.zst` | 名前付きバックアップ。自動削除しない | discord Lambda |
| `sessions/<slot>/` | 稼働ごとの記録（起動者・時刻・料金など）。自動削除しない | discord Lambda |
| `runtime/<slot>.json` | 稼働中のRunnerからの報告 | Runner |
| `runner/` | Runnerのコード | Terraform |

バケットはVersioningを有効にしています。`slots/` の過去の版は、非現行になってから7日を過ぎ、かつより新しい過去の版が5つを超えたものから削除されます。`sessions/` と `runtime/` の過去の版は1日で削除されます。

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
- Discord Application（Bot）。Botを対象のサーバーに招待し、通知チャンネルでメッセージを送信できる権限を付けておく

## 導入

1. Cloudflare APIトークン（権限: Zone / DNS / Edit、対象ゾーンのみ）を発行し、Parameter Storeに登録します。

   ```bash
   aws ssm put-parameter --type SecureString --name /ec2-dns-sync/cloudflare/api_token --value '<token>'
   ```

2. DiscordのBot TokenとPublic KeyをParameter Storeに登録します。

   ```bash
   aws ssm put-parameter --type SecureString --name /spot-play/discord/bot_token --value '<bot token>'
   aws ssm put-parameter --type SecureString --name /spot-play/discord/public_key --value '<public key>'
   ```

3. `.env.example` を `.env` にコピーし、各値を設定します。
   - `TF_VAR_discord_operator_role_id` を空にするとサーバーの全員が操作でき、ロールIDを設定するとそのロールを持つ人だけが操作できます。
   - `TF_VAR_instance_type_max_vcpus` / `TF_VAR_instance_type_max_memory_gib` は、Discordから指定できるインスタンスタイプの上限です（省略時は 8 vCPU / 64 GiB）。
4. Terraformを適用します。

   ```bash
   set -a; source .env; set +a
   cd terraform
   terraform init
   AWS_PROFILE=<admin-profile> terraform apply
   ```

   S3バケット `spot-play-<account_id>`、RunnerのIAMロール、Launch Template、S3 Gateway Endpoint、discord Lambda、ec2-dns-sync Lambdaなどが作られます。

5. スラッシュコマンドとInteractions Endpoint URLをDiscordに登録します。コマンドの定義を変えたときも再実行します。

   ```bash
   AWS_PROFILE=<admin-profile> uv run tools/discord-setup.py
   ```

## Slotの準備（Minecraft Java Editionの例）

```bash
B=$(terraform -chdir=terraform output -raw bucket)

# サーバー本体をbaseとして作る（Minecraft EULAへの同意が必要）
MINECRAFT_EULA=true examples/minecraft-java/make-vanilla-base.sh base.tar.zst

# 設定・スクリプト・baseを配置する
aws s3 cp --recursive examples/minecraft-java/slot/ "s3://$B/slots/minecraft-vanilla/"
aws s3 cp base.tar.zst "s3://$B/slots/minecraft-vanilla/base.tar.zst"
```

`make-vanilla-base.sh` が表示するJavaのバージョンを `slot.env` の `JAVA_VERSION` に設定してください。接続を許可するプレイヤーは `slot.env` の `WHITELIST_PLAYERS` に書きます（空ならホワイトリストを無効にします。Minecraft 26.3以降は既定でホワイトリストが有効です）。接続先のホスト名やインスタンスタイプは `slot.json` で変更できます。

既存のSlotへ `aws s3 sync --delete` を使わないでください。保存済みの `state.tar.zst` が削除されます。

### NeoForgeのMod構成

Minecraft 1.21.1用のNeoForgeサーバーも、同じMinecraft Java Slotを使えます。baseの作成にはJava 21・curl・tar・zstdが必要です。

```bash
# server-pack/には専用サーバー対応のmods/・config/・追加データなどを置く
MINECRAFT_EULA=true bash examples/minecraft-java/make-neoforge-base.sh base.tar.zst 21.1.215 server-pack/
```

- `slot.env` に `JAVA_VERSION=21`、`SERVER_ARGS_FILE=libraries/net/neoforged/neoforge/21.1.215/unix_args.txt` を設定します。`SERVER_ARGS_FILE` が空なら従来どおり `SERVER_JAR` を使用します。
- Javaヒープを固定する場合は `HEAP_MB` にMiB単位で指定します。空なら従来の `HEAP_RATIO` で計算します。OSやJavaのヒープ外メモリにも余裕を残してください。
- ゲーム・NeoForge・Modのバージョンを合わせ、描画などのクライアント専用Modはサーバー用のコピーから外します。既存ワールドを開く前に、新規ワールドで依存関係と起動を確認してください。
- 既存ワールドはディレクトリ全体を `world/` としてstateに含め、`server.properties` の `level-name` と合わせます。ホストの `level.dat` 内のPlayerと `playerdata` に差がないかも確認してください。
- Modが更新する設定や追加データは `STATE_PATHS` に加えます。RCONパスワードを含む `server.properties`、ログ、再生成可能な遠景キャッシュやMod独自のバックアップはstateに含めないでください。
- `make-neoforge-base.sh` は公式MavenのSHA256でインストーラーを検証します。Modの選別・導入、ワールド移行やその互換性検証は自動では行いません。

### Palworldの例

`examples/palworld/slot/` を作業用ディレクトリにコピーし、`slot.json` の `dns` と `slot.env` の `SERVER_PASSWORD` を設定してから、`slots/palworld/` へアップロードしてください。パスワードを設定したファイルはコミットしないでください。

- Steam版の専用サーバーです。x86_64のAL2023、既定で4vCPU・16GBを使います。大きなワールドではメモリを増やしてください。
- baseは不要です。起動のたびにDepotDownloaderで最新のサーバー本体を取得するため、クライアントも対応するバージョンが必要です。DepotDownloader自体はバージョンとSHA256を固定しています。
- 接続先は `dns` に設定したホスト名のUDP 8211です。REST API（TCP 8212）は公開せず、インスタンス内からだけ使用します。管理者パスワードは起動ごとに生成します。
- 人数取得、checkpointの保存要求、停止はREST APIを使います。ワールドは初回に新規作成し、`SaveGames` とワールドIDを含む `GameUserSettings.ini` をstateに保存します。パスワード入りの設定やログ、サーバー本体は含めません。
- checkpointは保存要求後のファイルをアーカイブします。稼働中の全ファイルに対するトランザクショナルなスナップショットではありません。ファイルの更新をtarが検出した場合は失敗として扱い、以前のstateを残します。

## 使い方

| コマンド | 動作 |
| --- | --- |
| `/spot start <slot> [market] [instance_type]` | 起動する |
| `/spot stop <slot> [force]` | 保存してから停止する。`force:true` なら保存せずに停止する |
| `/spot status [slot]` | 状態を詳しく表示する。slotを省略すると先頭の4件 |
| `/spot list` | Slotの一覧と要約を表示する |
| `/spot history <slot>` | 直近10回の稼働を表示する |
| `/spot cost [month]` | 月（`YYYY-MM`、UTC。省略時は今月）のSlotごとの料金を表示する |
| `/spot backup <slot> [name] [note]` | 保存済みのstateを名前付きでコピーする。稼働中でも実行可 |
| `/spot backups <slot>` | 名前付きバックアップとstateの世代を表示する |
| `/spot restore <slot> <backup>` | 停止中のSlotのstateをバックアップから戻す |
| `/spot config <slot> <instance_types>` | `slot.json` の `instance_types` を書き換える |

操作できるのは設定したDiscordサーバーの中だけで、DMや他のサーバーからの操作は受け付けません。Slot名の入力候補には稼働中・停止中を併記します。Runnerのログはインスタンス上で `journalctl -u spot-play-runner` で確認できます。

### 起動

- 通知チャンネルに起動の進捗（インスタンスの起動、Slotの取得、setup・restore・startの各段階）を表示し、段階が進むたびに更新します。
- 接続できるようになると、進捗の表示を消して、起動した人をメンションした通知を送ります。通知には接続先、各段階の所要時間、［停止］［状態］ボタンが付きます。起動に失敗した場合は、進捗の表示にエラーを出します。
- 起動済みのSlotを起動しようとすると、接続先と状態を返します。
- `market:オンデマンド` を指定すると、Spotを試さずにオンデマンドで起動します。`slot.json` の `allow_on_demand_fallback` の設定によらず使えます（この設定は、Spotが取れなかったときの自動切り替えだけを決めます）。
- `instance_type` を指定すると、`slot.json` を変えずに、その回だけそのタイプで起動します（後述）。

### 停止

- 接続中の人がいる、または接続人数が分からないときは、確認ボタンを表示します。0人と分かっていれば、すぐに停止します。通知の［停止］ボタンも同じです。
- `force:true` は、確認ボタンを押すと保存せずに停止します。前回の保存以降の進行は失われます。
- 確認ボタンには確認したときのインスタンスが記録されており、押すまでの間にインスタンスが入れ替わっていれば停止しません。

### インスタンスタイプの指定

`/spot start` の `instance_type` と `/spot config` で指定できるのは、次の条件を満たすタイプだけです。入力候補には、条件を満たすタイプがvCPU・メモリと現在のSpot単価（AZの最安値）付きで表示されます。

- vCPUとメモリが `.env` の上限以内
- GPU・FPGAなどのアクセラレータを持たない
- Slotの現在のアーキテクチャ（arm64 / x86_64）と同じ。baseがアーキテクチャに依存しうるため、アーキテクチャを変えるときは人間がbaseと `slot.json` を作り直してください

`instance_type` を指定した起動では、そのタイプだけを3つのAZで試します。取れなくても `slot.json` のタイプには切り替えません。

`/spot config` はカンマ区切りで8個まで、優先順に指定します。次回の起動から反映されます。`instance_types` 以外のフィールドは変えずに、`slot.json` をインデント2のJSONとして書き戻すため、手書きの書式は保持しません。S3上の `slot.json` が正となるので、手元のファイルからアップロードし直す前に `aws s3 cp s3://<bucket>/slots/<slot>/slot.json .` で取得し直してください。

### 状態の確認

`/spot status` は次の内容を表示します。

- 稼働中: タイプ・購入方法・AZ、接続先とIPアドレス、起動者、時間単価とここまでの料金、Runnerからの報告（後述）
- 停止中: 前回の稼働（日時、時間、タイプ、料金、停止理由）
- 共通: 最終保存（時刻、種類、サイズ）、`slot.json` の設定（候補タイプ、オンデマンドへの切り替え、ディスク、ポート、自動停止の設定）

`/spot list` は、Slotごとに次の要約を表示し、停止中のSlotには［起動］ボタンを付けます。

- 稼働中: タイプ・購入方法、接続人数（起動中なら段階）、経過時間、ここまでの料金
- 停止中: 次に使うタイプ、前回の稼働の時間と料金
- 共通: 接続先、最終保存、stateのサイズ、今月の料金

### Runnerからの報告

Runnerは起動の各段階の切り替わりと、稼働中は60秒ごとに `runtime/<slot>.json` へ稼働状況を書き込みます。`/spot status` に表示するのは次の内容です。

- 段階（起動中の各段階、稼働中、停止処理中と停止理由）
- 接続人数（`players.sh` の結果。`players.sh` がないSlotでは常に「不明」）
- 無人停止・最大稼働時間で止まる時刻、次のcheckpointの予定と前回の結果
- OS全体のCPU・メモリ・ルートディスクの使用量。ゲーム内部の値（JVMヒープなど）は含みません

最大稼働時間は、起動の完了（接続できる状態になった時点）から数えます。discord Lambdaは稼働中のインスタンスの報告だけを使い、3分以上更新されていない報告は「古い報告」と表示して、停止の確認の判断には使いません。

### 稼働記録と料金

`/spot start` で起動するたびに、`sessions/<slot>/<起動時刻UTC>-<instance_id>.json` に稼働記録を作り、Runnerイベントと終了イベントで更新します。終了時に料金を確定し、停止の通知に内訳を添えます。`/spot history` と `/spot cost` はこの記録を集計します。

料金はUSDの概算です。

- インスタンス: Spotは起動から終了までのSpot価格履歴（そのタイプとAZ）から、オンデマンドはPrice List APIの単価から計算します
- EBS（gp3）とPublic IPv4: Price List APIの単価 × 稼働時間です
- 稼働時間は起動（EC2のLaunchTime）から終了イベントまでです。S3と通信料は含みません
- 月はAWSの請求と同じくUTCで区切り、月をまたぐ稼働は起動した月に数えます
- 記録より前の稼働や、終了を記録できなかった稼働（Lambdaの障害など）は「料金不明」と表示し、合計に含めません

### バックアップと復元

`/spot backup` は、最新のcheckpointまたは停止時のstateを `backups/<slot>/<name>/state.tar.zst` にコピーします。実行時のプレイ状況を新たに保存する操作ではありません。

- 名前は小文字の英数字とハイフンのみです。省略すると日本時間の日時（例: `20261025-153000`）になります。同名への上書きは拒否します
- `note` のメモ（100文字まで）は、メタデータ `note` にパーセントエンコードして保存します
- 元のstateのメタデータ（`kind` などRunnerが付けるもの）に加えて、元の保存時刻と版を `source-saved-at` / `source-version-id` に残します
- 上限は5GiBです

`/spot backups` は、名前付きバックアップ（新しい順に15件）とstateの世代（S3 Versioningの版、新しい順に10件）を表示します。停止中なら、選択メニューから復元元を選べます。`source-saved-at` のない古いバックアップは、作成時刻を表示します。

`/spot restore`（または一覧の選択メニュー）は、確認ボタンを押すと次の順に復元します。

1. lockを作り、復元の間は起動できないようにします。稼働中・起動処理中なら復元しません
2. 今のstateを `pre-restore-<日本時間の日時>` という名前でバックアップします
3. 復元元の版を固定して、`slots/<slot>/state.tar.zst` にコピーします。手順2で読んだ版から変わっていれば中止します
4. lockを消します。次回の起動から、復元したstateで始まります

復元したstateには、復元元のメタデータに加えて `restored-from`（`backup:<name>` / `version:<VersionId>`）を付けます。

5GiBを超えるstateは、次のように手動で復元してください。Slotを正常に停止し、EC2の終了とlockの解放まで確認してから行い、作業中は他の人が起動しないようにします。

```bash
B=$(terraform -chdir=terraform output -raw bucket)
SLOT=palworld
NAME=before-update
# 復元前に /spot backup で現在のstateも別名で保管しておく
aws s3 cp "s3://$B/backups/$SLOT/$NAME/state.tar.zst" "s3://$B/slots/$SLOT/state.tar.zst"
```

stateだけを戻すため、当時のゲーム本体・Modとの互換性も確認してください。特に自動更新するゲームでは、古いセーブを新バージョンで読めるとは限りません。

## Slotの書き方

`slot.json`・`slot.env`・スクリプトの書き方は `examples/minecraft-java/slot/` を参考にしてください。

`players.sh` からは、Runnerが用意する `sp-probe` で接続人数を取得できます。

```bash
sp-probe mcping <port>   # Minecraft Server List Ping
sp-probe a2s <port>      # Steam A2S_INFO
sp-probe traffic <tcp|udp> <port> [--min-bytes-per-sec N]
```

`traffic` は人数を取得できないゲーム向けの代替です。Runnerが30秒間隔で採取する受信バイト数から、しきい値未満なら0、以上なら1を返します。しきい値の既定は128バイト/秒です。受信量は実人数ではないため、検索・スキャンでも稼働と判定したり、通信が少ないプレイヤーを見逃したりします。ゲームごとに実測し、しきい値を指定してください。Palworldの例はこの推定ではなくREST APIの人数を使います。

対象は `slot.json` の `ports` です。範囲指定はその範囲全体の合計を返します。ループバック通信は含みません。観測が2回揃う前、90秒以上古い場合、カウンタのリセット・取得失敗時は非0終了とし、無人とは扱いません。カウンタはrootが管理し、ゲームユーザーは `/run/spot-play/traffic.json` を読むだけです。

## Spot中断の模擬

AWS FISの実験テンプレートを用意しています。`ManagedBy=spot-play` タグを持つ稼働中のSpotインスタンスから1台を選び、2分後に中断します。対象を選べないため、インスタンスが1台だけのときに使ってください。

```bash
aws fis start-experiment --experiment-template-id "$(terraform -chdir=terraform output -raw fis_spot_interruption_template_id)"
```

## 開発

```bash
uv run pytest
uv run ruff check . && uv run ruff format --check .
# RunnerはAL2023標準のPython 3.9で動くため、Runner関連のテストは3.9でも通す
uvx --python 3.9 --with pytest pytest -p no:cacheprovider tests/test_runner.py tests/test_sp_probe.py tests/test_runtime_report.py
```
