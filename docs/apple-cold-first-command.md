# 空の Apple イメージストアとホームから初回コマンドを測る

Apple silicon Mac で、未起動の Apple container サービスに新しいデータディレクトリを割り当て、最初の実コマンドが出力するまでを `time.monotonic()` で測定します。workbench は一般ユーザーで Cargo と rustfmt を起動して Vim 設定の書き込み権限を確認します。Codex は一般ユーザーで実行し、フル設定ではプラグイン本体、ユーザー所有の bootstrap 記録と設定、同梱スキルを確認します。

## 再現

Apple container 1.0.0、対応する arm64 カーネル、公式 `ghcr.io/apple/containerization/vminit:0.33.3`、比較する Linux arm64 イメージがローカルで利用できる Mac を使用します。配布元には以前取得した OCI blob を使い、測定先はイメージごと、試行ごとに作成します。配布元と測定先は独立しています。専用の空いている macOS ログインで実行してください。Apple container はログインごとに同じ launchd サービス名を使います。既存サービスやプラグインが登録されている場合、ベンチマークは起動前に終了します。実行中はこのログインの Apple CLI を他の作業で使用しないでください。[Apple のサービス起動処理](https://github.com/apple/container/blob/1.0.0/Sources/ContainerCommands/System/SystemStart.swift)

```sh
python3 tests/benchmark-cold-first-command.py \
  --case before workbench localhost/before/workbench:baseline \
  --case after workbench localhost/after/workbench:candidate \
  --samples 3 --output workbench-cold.json

python3 tests/benchmark-cold-first-command.py \
  --case before codex localhost/before/claude-codex:baseline \
  --case after codex localhost/after/claude-codex:candidate \
  --mode latest --skills full --verify-both --samples 3 --output codex-cold.json
```

`--source-store` は読み取り元の Apple ストア、`--scratch` は sparse file を扱える APFS 上の一時ディレクトリです。`--inventory` と `--inventory-blobs` には、再エンコード等で作成した参照・descriptor の JSON 対応表と、その `blobs/sha256` ディレクトリを指定できます。通常の読取元ストアに候補を登録する必要はありません。明示的な起動モードの比較には `--case-mode after on-demand-latest` を使えます。`--verify-both` では最初の Codex の完了時刻を記録した後、同じ VM で Claude の実行とプラグインの登録・実体も確認し、両方が利用可能になるまでの時間と受信量を追加で記録します。Claude を先に利用する場合は、各 `--case` のターゲットを `claude` にすると検証順が逆になります。

## 計測区間

- 新規のアプリケーションルートと HOME が空であることを確認してタイマーを開始します。公式 CLI の `system start --app-root` で専用サービスを起動します。配布元はループバック HTTP の読み取り専用 OCI レジストリです。初期化用イメージを固定し、公式 CLI で実際に取得・展開します。
- カーネルは手元にある実行可能な Linux バイナリを同じ HTTP サーバーから受信し、`container system kernel set --binary` で専用サービスにインストールします。Apple パッケージや Kata の公開リリースアーカイブを初めてダウンロードする時間はこの条件に含みません。
- `container image pull --platform linux/arm64 --scheme http` がアプリの複製先ストアへ取得・EXT4 展開します。この 1 コマンドの時間をまとめて記録します。各 HTTP リクエストの時刻・digest・返却バイト数も残します。[Apple の pull と unpack](https://github.com/apple/container/blob/1.0.0/Sources/ContainerCommands/Image/ImagePull.swift)
- 同じサービスでリポジトリの `make test engine=apple` を起動します。通常のイメージ、VM とエントリーポイントを通り、テスト用ディレクトリでコマンドを実行します。ホストの SSH ファイル・エージェントと Docker ソケットは無効です。Codex の `--mode latest` は通常の更新を含み、`--mode on-demand` は同梱の実行ファイルを利用します。ゲストのネットワーク受信バイト数（loopback を除く）は、ホストの OCI 配布に使った HTTP 応答サイズと別々に記録します。
- JSON の `firstCommandFromEmptySeconds` はサービス起動前から期待するコマンド結果・権限の確認完了が届くまで、`firstAppRequestToCommandSeconds` はアプリ本体の最初のレジストリ要求から同じ完了点までです。`exitFromEmptySeconds` は VM の終了を含みます。取得先の全 arm64 descriptor とカーネルの SHA-256、作成された EXT4 スナップショットを計測後に検査します。結果は各回のサービス停止・一時ファイル削除が成功した後で保存します。
- 比較順序は試行ごとに反転します。APFS と OS のページキャッシュは通常通り動作します。この結果には利用者の WAN 回線、レジストリ認証、課金は含まれません。ゲストによる外部パッケージ取得は実行したモードの時間に含まれます。
