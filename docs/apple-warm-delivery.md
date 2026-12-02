# 保存済みの Apple ディスクから新しい VM を起動する

公式の `hinoshiba/workbench` と `hinoshiba/claude-codex` の準備済みディスクを使うと、起動に成功したリリースの OCI index、Linux arm64 manifest、config、補助 manifest の JSON が Mac の利用者専用キャッシュに保存されます。各 JSON の上限は 128 KiB です。キャッシュの外にあるホストファイルや別のレジストリからのイメージにはこの最適化を適用しません。

`latest` や週タグを使うオンライン起動は毎回レジストリから現在の index を取得します。前回と同じ内容であれば、保存した 3 個のオブジェクトを index から順に SHA-256 とバイト数で検証し、arm64 と補助ディスクの対応を確認します。`tag@sha256:…` では、指定した SHA-256 に一致する保存済み index と利用可能なローカル EXT4 があれば、レジストリへの問い合わせも省けます。公開タグが移動した場合や保存データが欠けた場合は改めて取得します。オンラインで認証拒否や 404 が返った場合、`apple_rootfs=y` はエラーを返し、`auto` は従来の通常 OCI 取得を試みます。

## 公開 Workbench での実測

2026 年 12 月 2 日、Apple M1 Pro（16 GiB、macOS 26.5.2、Apple container 1.0.0）で、公開 `hinoshiba/workbench:202648` の index `5daca6296f38…` を使いました。すべての試行で新しい Workbench VM を起動し、一般ユーザーの Cargo、rustfmt と Vim 設定への書き込みを確認しました。取得時刻をそろえるため、各条件で旧→新、新→旧、旧→新の順に実行しました。[全 12 試行の生記録](benchmarks/public-workbench-warm-metadata.json)

| 指定 | 旧版の各起動（秒） | 新版の各起動（秒） | 中央値の変化 | ランチャーの OCI HTTP 試行 |
|---|---|---|---|---|
| 週タグ | 8.226 / 8.372 / 8.585 | 4.666 / 4.607 / 4.950 | 8.372 → 4.666 秒（44.27% 短縮） | 6 → 3 |
| 同じ index の digest を併記 | 8.137 / 8.922 / 8.220 | 2.302 / 2.274 / 2.240 | 8.220 → 2.274 秒（72.33% 短縮） | 6 → 0 |

対象は `make test target=workbench` を実行してゲスト検証が終了するまでです。Mac のランチャーが発行したリクエストのうち、週タグで残った 3 回は認証チャレンジ、トークン取得、トークン付き index 取得でした。料金と TLS の総通信量は測定対象外です。

## 週タグの再確認

既に取得済みの公式イメージの週タグや `latest` では、Docker Hub の当該リポジトリ専用の匿名 pull トークンを先に取得して、そのトークンで現在の index を確認します。プロキシや独自の証明書設定がある場合、または先行取得に失敗した場合は、レジストリが指定する通常の認証手順を使います。

同じ Mac で新しい公開 index `0ed0b9031111…` を固定し、各試行で VM を作り直して Cargo と rustfmt を実行しました。週タグでの起動とコマンド完了は中央値で **4.725 秒から 3.777 秒へ、20.07% 短縮**しました。タグの指す先は毎回オンラインで検証しています。[全 12 回のゲスト起動と 8 回の index 取得記録](benchmarks/public-workbench-warm-scoped-token.json)

| 指定 | 通常認証の各起動（秒） | 先行取得を有効にした各起動（秒） | Mac のランチャーによる各回の HTTP 試行 |
|---|---|---|---|
| 週タグ | 4.876 / 4.725 / 4.693 | 3.769 / 3.812 / 3.777 | 3 → 2 |
| 同じ index の digest を併記 | 2.396 / 2.433 / 2.427 | 2.377 / 2.327 / 2.511 | 両方とも 0 |

認証と index 本体の取得時間も別に 4 対計測し、中央値は 2.557 秒から 1.510 秒になりました。全 8 回の応答は同じ 5,963 バイトで SHA-256 が一致しました。

## 再現手順

Apple silicon の専用ログインで、Apple container サービスが未登録の状態から実行します。最初に公開イメージを実際に起動してキャッシュを作り、比較では同じ Apple サービス上に毎回新しい VM を作ります。テスト完了後に一時サービスとストアを取り除きます。

```sh
python3 tests/benchmark-warm-apple.py --target workbench \
  --baseline "$BASELINE" --candidate "$CANDIDATE" --image hinoshiba/workbench:latest \
  --samples 3 --output warm-workbench.json

python3 tests/benchmark-warm-apple.py --target codex \
  --baseline "$BASELINE" --candidate "$CANDIDATE" --image hinoshiba/claude-codex:latest \
  --samples 3 --output warm-ai.json
```

`BASELINE` と `CANDIDATE` には比較する 2 つの Git checkout の絶対パスを指定します。`--digest sha256:…` で公開 index を固定できます。Workbench はタグ指定と digest 指定それぞれで Cargo と rustfmt を実行します。古いランチャーが参照記録を書き換えるため、Workbench の 2 つの HOME には同じ実ディスクから APFS clone した初期状態を用意します。HTTP 回数には Mac のランチャーで発生した認証要求・再試行も含みます。

AI の場合は 1 つの HOME を使い続け、通常の `make target=codex` または `make target=claude` で両方の CLI を起動し、外部通信を制限したゲストで 4 プラグインを実行します。各回の前後で上流の latest を確認します。JSON にはバイナリが起動した時間、両コマンドが検証を終えた時間、プラグインが使用可能になった時間、ゲストの受信バイト、保持した npm アーカイブのバイト数を記録します。[測定スクリプト](../tests/benchmark-warm-apple.py)

現在のランチャーだけを繰り返す場合は、同じ HOME で初期化後に可変タグを毎回オンラインで確認します。次の例は独立した 3 台の VM を起動し、各回で最新版の両 CLI と 4 プラグインを検証します。

```sh
python3 tests/benchmark-warm-apple.py --target codex --steady-mutable \
  --candidate "$CANDIDATE" --image hinoshiba/claude-codex:latest \
  --digest "$INDEX" --samples 3 --output warm-current-ai.json
```

M1 Pro・macOS 26.5.2・Apple container 1.0.0 で、公開 `202648`（index `0420c25c…`）とランチャー `7f96549` を使いました。初期化済みの同じ HOME で新しい VM を 3 回起動すると、Codex 0.173.0 と Claude 2.1.334 の両コマンド終了は 10.792、10.923、10.948 秒、4 プラグインの実行完了は 11.364、11.515、11.534 秒でした。毎回ランチャーが Docker Hub の匿名トークンを 1 回取得し、可変タグの manifest を 1 回確認しました。ゲストの受信量の中央値は 727,845 バイトです。[初期化と全 3 回の実行記録](benchmarks/steady-public-mutable-ai.json)

過去の通常 OCI が既定だった Workbench と現在の準備済み Workbench を比較する場合は、上の Workbench コマンドに `--previous-stock-digest "$OLD_INDEX" --digest "$NEW_INDEX"` を加えます。2つの公開 index を固定して、それぞれのバージョンが既定の起動方式で個別の HOME を準備し、同じ専用サービスで毎回新しい VM を起動します。各試行で旧版の通常 OCI スナップショットと新版の準備済みディスクを区別し、Cargo と rustfmt の両方を実行します。

## AI ディスク取得中の Workbench

同じ Mac・同じ HOME で、新しい AI ディスクを取得している間に、すでに準備済みの Workbench で Cargo と rustfmt を起動しました。両方とも実際の Apple VM です。AI の XZ を要求した時点で Workbench を開始し、毎回 Codex のコマンド終了とゲスト・ボリュームの回収も確認しました。比較には 202648 の固定した公開 index と M1 Pro を使っています。[各回のコマンド、時間、起動段階](benchmarks/public-apple-concurrent-workbench.json)

| Workbench の起動条件 | 変更前 | 変更後 |
| --- | ---: | ---: |
| 単独起動（各 1 回） | 2.437 秒 | 2.433 秒 |
| 同じ HOME で AI を取得中（交互 3 対の中央値） | 15.659 秒 | 2.576 秒 |

短縮率は同時起動時に 83.55% でした。Workbench のディスクのクローンが完成してから Apple に起動を要求するまでが、中央値で 11.868 秒から 0.069 秒になりました。起動後の自動キャッシュ掃除は、別のダウンロードが進んでいる場合に次の起動へ延期します。`make clean` など明示的に依頼した掃除は、ダウンロードが終わるまで待ちます。ほかの起動も中断した場合、不要なテンプレートは次の掃除まで残ります。

専用の Apple サービスを使える Mac で次のコマンドを実行できます。`BASELINE` と `CANDIDATE` に比較元と比較先の checkout の絶対パスを指定してください。各条件の AI CLI は `AI_TOOLS=cached` で、バックグラウンド取得と Workbench の競合を測ります。

```sh
python3 tests/benchmark-concurrent-apple.py --baseline "$BASELINE" --candidate "$CANDIDATE" \
  --workbench 'hinoshiba/workbench:202648@sha256:0ed0b903111102f5f482f7991aaa77baba308a86f4421d03d75fcad741358116' \
  --ai 'hinoshiba/claude-codex:202648@sha256:69f9d6c835bd8c95c032851135c1d94b4c3b0384f8f97810904fb991b93df07c' \
  --samples 3 --output concurrent.json
```
