# 空の Apple イメージストアとホームから初回コマンドを測る

Apple silicon Mac で、未起動の Apple container サービスに新しいデータディレクトリを割り当て、最初の実コマンドが出力するまでを `time.monotonic()` で測定します。workbench は一般ユーザーで Cargo と rustfmt を起動して Vim 設定の書き込み権限を確認します。AI は一般ユーザーで実際の `codex --version` または `claude --version` を実行し、フル設定ではプラグイン本体、ユーザー所有の bootstrap 記録と設定、同梱スキルを確認します。

## Codex を最初に使う場合

Apple M1 Pro で、通常の OCI レイヤーを毎回新しいストアへ取得し、Codex を先に使ってから同じ VM で Claude も検証しました。各条件 3 回の中央値です。全 9 回で Codex 0.172.0、Claude 2.1.332 とフル設定のプラグインを確認しました。MB は 100 万バイトです。[各試行の時刻・digest・HTTP 応答](benchmarks/apple-first-command/codex-latest.json)

| 起動条件 | 空の状態から Codex | 空の状態から両方 | ゲスト受信（Codex まで） | ゲスト受信（両方まで） |
|---|---:|---:|---:|---:|
| 従来の `latest` | 56.55 秒 | 56.57 秒 | 476.67 MB | 476.67 MB |
| 先読みを試した候補の `latest` | 52.64 秒 | 52.66 秒 | 473.12 MB | 473.12 MB |
| 同じ候補の `on-demand-latest` | 38.12 秒 | 55.75 秒 | 194.73 MB | 473.12 MB |

`on-demand-latest` では、従来の `latest` に比べ、最初の Codex までの受信量が 59.1%、通算時間が 32.6% 減少しました。Claude を続けて使用すると両方の準備が必要になります。既定の `latest` 同士の比較では、イメージ取得後の Make 起動から最初の結果までが 27.39 秒と 27.27 秒でした。全体の 3.91 秒差の大部分は取得・展開時間のばらつきです。この検証を受けて、既定のプラグインの先読みは採用せず、公開候補では従来のスクリプトを復元しました。最初の試行中に別のファイル圧縮処理が終了し、途中の約 10 秒間にローカルの単体テストが動きました。ローカル配布元から受信したカーネル・初期化用イメージ・AI イメージの合計はそれぞれ 1,043.60 MB、1,043.61 MB、1,043.61 MB です。

最終版の `on-demand-latest` で Claude を先に使う順序も 1 組確認しました。従来の `latest` と比べ、Claude とプラグインが使えるまでが 53.46 秒から 48.10 秒、ゲスト受信量が 476.76 MB から 254.73 MB でした。続けて Codex を呼ぶと、両方の完了は 53.48 秒から 55.46 秒になりました。両条件の CLI バージョンとプラグインは一致しました。[Claude 先行の実測](benchmarks/apple-first-command/claude-release.json)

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
- 比較順序は試行ごとに反転します。APFS と OS のページキャッシュは通常通り動作します。ローカル配布元の結果には利用者の WAN 回線、レジストリ認証、課金は含まれません。ゲストによる外部パッケージ取得は実行したモードの時間に含まれます。モデルへの推論リクエストやトークン料金は測定していません。

## 配布済み EXT4 との比較

OCI インデックスに同じ arm64 manifest を subject とする EXT4 アーティファクトがある場合、`--prepared after` は該当条件の Make に `apple_rootfs=y` を指定します。この条件だけの配布元から通常の OCI レイヤーを除外し、イメージの設定、アーティファクトとそのアーカイブを提供します。元イメージと同じ一般ユーザー、権限、ツール、プラグインを検証します。

```sh
python3 tests/benchmark-cold-first-command.py \
  --case before workbench localhost/workbench:prepared \
  --case after workbench localhost/workbench:prepared \
  --prepared after --inventory prepared.json --inventory-blobs /path/to/blobs/sha256 \
  --checkout /path/to/checkout-with-apple-rootfs --samples 3 --output prepared-workbench.json
```

同じ公開インデックスを両条件に指定すると、`apple_rootfs=n` 側で補助アーカイブを取得しないことも HTTP 記録で検証できます。入力インベントリの `index`、`manifest`、`config`、`layers` は通常の OCI 記述子です。準備済みイメージには `artifact`（OCI artifact manifest）、`empty`（empty config）、`archive`（gzip の sparse EXT4 アーカイブ）の各記述子も指定します。配布側のファイルは計時前に検証します。初回の HTTP 取得・アーカイブ検証・復元・実 VM 用の専用ボリューム作成は Make 内で計時されます。`imagePullAndUnpackSeconds` はこの条件では `null` です。両条件に共通する最初の HTTP 要求からの時間、最終 HTTP 応答から完了までの時間、サービス起動前からの通算時間も保存します。終了後に専用ボリュームが残っていないこと、キャッシュした EXT4 の論理サイズを確認します。

回線速度だけを一定にしたローカル比較には `--publisher-mbps 200` のように上限を指定できます。通常 OCI の並列レイヤー取得も、補助アーカイブの単独取得も同じ共有帯域を消費します。初期化用イメージとカーネルはこの上限の対象外です。遅延、パケット損失、CDN の応答は再現しません。

公開済みのタグは同じハーネスの `--public` で比較できます。Apple CLI の配布元は専用ループバックですが、リレーは各回の GET を Docker Hub への匿名 HTTPS 要求としてストリーミングし、サイズと SHA-256 を照合します。アプリの blob をローカルに事前取得する処理はありません。比較前にタグを digest に固定し、リレーの HEAD 応答にはそのメタデータを使います。各回の匿名認証、CDN 転送とローカル中継は時間に含まれます。バイト数は成功した OCI オブジェクトとカーネルの応答本文で、HTTP ヘッダー・TLS・認証応答を含みません。カーネルと vminit の配布元は先のローカル条件と共通です。公開レジストリの操作には個人の Docker ログインや Keychain を使用しません。

```sh
release=hinoshiba/workbench:latest
python3 tests/benchmark-cold-first-command.py \
  --case normal workbench "$release" --case prepared workbench "$release" \
  --public normal --public prepared --prepared prepared \
  --samples 1 --output public-workbench.json
```
