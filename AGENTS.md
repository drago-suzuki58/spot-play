# spot-play 開発ルール

設計の正本は人間が管理する非公開の設計ドキュメント。決定事項・契約・エージェントへの指示に従う。エージェントは設計ドキュメントを編集しない。更新が必要な内容は人間に報告する。

## 守ること

- Runner・Lambda・Terraformにゲーム固有のロジックを書かない。ゲーム固有の処理は `examples/` のSlotスクリプトにだけ置く。
- 契約（slot.json、Slotスクリプト、Runnerイベント、S3レイアウト）を変える場合は事前に人間へ確認する。
- `ec2-dns-sync` はspot-playのコードやタグ（`Slot`, `ManagedBy`）に依存させない。
- 秘密情報をコード・tfvars・Terraform state・ログ・コミットに含めない。EC2にDiscord / Cloudflareのトークンを渡さない。
- IAMは最小権限で書き、付けられるものにはタグ条件を付ける。
- `.tf` に `profile` を書かない。Terraform stateはローカル（`terraform/terraform.tfstate`、gitignore済み）。
- Terraformの実行前に `set -a; source .env; set +a` で非秘密の設定を読み込む。
- AWS操作は `AWS_PROFILE=drsz-readonly` を基本とする。apply・リソース作成は `drsz-admin` で行ってよい（2026-10-24 人間が許可）。

## Runner

- `runner/spot_play_runner.py` はAL2023標準のPython 3.9で動かす。標準ライブラリとAWS CLIだけを使い、3.9で使えない構文を書かない。
- 停止は必ず `Runner.stop()` を通す。例外は、保存失敗後の最終期限（`max_hours` + 1h）での強制shutdownだけ。
- daemon（`run`）は終了するとsystemdがゲームごと止めるため、監視ループから戻らない。
- stateの書き込み（checkpointとfinal）は `state.lock` で排他する。判定ロジックは `Monitor` に置き、pytestで検証する。
- trafficのnftables操作はrootのRunnerだけが行う。ゲームユーザーにはnft・sudoの権限を与えず、観測失敗・古い観測を無人判定に使わない。
- 確認: `uv run pytest`、`uvx --python 3.9 --with pytest pytest -p no:cacheprovider tests/test_runner.py tests/test_sp_probe.py tests/test_runtime_report.py`、`uv run ruff check .`

## Lambda

- Python 3.12。Lambdaランタイム標準のboto3以外の依存を持たせない（Terraformの `archive_file` でディレクトリをそのままzip化する）。
- `ec2-dns-sync` はモジュール `terraform/modules/ec2-dns-sync` とコード `lambdas/ec2-dns-sync` で完結させる。
- slot.jsonの検証は `runner/slot_contract.py` だけに書く。Runnerはこれをimportし、discord Lambdaのzipにも同じファイルを含める。
- discord Lambdaの表示はComponents V2で `views.py` に集める。コマンド定義（`commands.py`）を変えたら `tools/discord-setup.py` で再登録する。
- lockの削除は必ずVersionIdを指定する（並行する処理が作った新しいlockを消さないため）。
- backupはコピー元のVersionIdを固定し、コピー先は `IfNoneMatch="*"` で上書きを拒否する。

## 一時ファイル

検証用のbase、SSM補助スクリプトなどは `.dev/` に置く。
