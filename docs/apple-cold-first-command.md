# 空の Apple イメージストアとホームから初回コマンドを測る

Apple silicon Mac で、未起動の Apple container サービスに新しいデータディレクトリを割り当て、最初の実コマンドが出力するまでを `time.monotonic()` で測定します。workbench は一般ユーザーで Cargo と rustfmt を起動して Vim 設定の書き込み権限を確認します。AI は一般ユーザーで実際の `codex --version` または `claude --version` を実行し、フル設定ではプラグイン本体、ユーザー所有の bootstrap 記録と設定、同梱スキルを確認します。

対応する Apple AI イメージの初回起動では、公式 npm アーカイブを取得中にゲストが起動すると、ホストが受信済みの部分を APFS の読み取り専用スナップショットで引き渡せます。ゲストは npm の最新版と配布元を照合し、残りのバイトを取得してアーカイブ全体の SHA-512 を検証します。途中のデータは一時ファイルとして扱います。独自の npm・プロキシ・認証設定がある場合や、配布元の版・範囲・ハッシュの照合に失敗した場合は、通常のインストール経路を使います。

## 公開 Workbench の初回起動時の既定動作

2026 年 12 月 2 日、Apple M1 Pro（16 GiB、macOS 26.5.2、Apple container 1.0.0）で、公式 Workbench を空の HOME と Apple ストアから起動しました。両条件で `apple_rootfs` を省略し、Docker Hub の同じ index `fd95d00aa6aa…` を指定しました。サービス起動、カーネル、vminit、ルートディスクの取得を含め、一般ユーザーで Cargo 1.100.0、rustfmt 1.11.0、Vim 設定への書き込み権限を確認するまでの中央値は **73.44 秒から 29.49 秒へ、59.85% 短縮**しました。[全6回の生データ](benchmarks/apple-first-command/public-workbench-default.json)

| 計測順 | 旧版の OCI（秒） | 新版の準備済み BGZF（秒） |
|---|---:|---:|
| 旧 → 新 | 87.05 | 29.34 |
| 新 → 旧 | 73.44 | 29.49 |
| 旧 → 新 | 59.22 | 31.07 |

OCI の arm64 レイヤー29個は計 863,343,228 バイト、BGZF は 892,614,211 バイトです。新版は公式 Kata の同一カーネルを単体で取得し、検証した EXT4 をゲストに複製します。短縮率は初回コマンドまでの経過時間です。ネットワークの速度は制限していません。SSH と Docker ソケットは計測用ゲストで無効にしています。[起動オプション](options.md)

同じ公開 BGZF と既定の準備済み起動を使い、ホストの起動順序だけを変えた比較も行いました。空のストアを作るプロセスが Apple サービスとカーネルの起動中に OCI メタデータを取得すると、ディスク取得開始の中央値は 9.895 → 4.147 秒、最初の実コマンドまでは **29.497 → 24.346 秒（17.46% 短縮）**でした。順序を交互にした3組すべてで同じ Cargo、rustfmt、Vim 設定の権限を確認しました。[実行6回・各段階の時刻と起動コードの SHA](benchmarks/apple-first-command/public-workbench-overlap.json)

再現時は旧版の `ba9fc31` と新版の `4294bc5` をそれぞれチェックアウトし、新版から次を実行します。

```sh
image=hinoshiba/workbench:latest@sha256:fd95d00aa6aad3de5dd4ebcee067e70a7d94a137e65a5cbb43e7601fd400b7c3
python3 tests/benchmark-cold-first-command.py --direct-product --trace-stages \
  --case stock workbench "$image" --case prepared workbench "$image" \
  --public stock --public prepared --default-delivery stock --default-delivery prepared \
  --prepared prepared --case-checkout stock "$old_checkout" --samples 3 --output workbench.json
```

## Linux で準備した EXT4 と通常の OCI 取得

2026 年 12 月 1 日（日本時間）、Apple M1 Pro（16 GiB、macOS 26.5.2、Apple container 1.0.0）で、同一の公開形式の OCI インデックスから、通常の arm64 レイヤーを取得する条件と、Linux で事前に作成した BGZF 圧縮の EXT4 を取得する条件を比較しました。ローカル配布元から毎回新しいストアとホームへ取得し、一般ユーザーによる実コマンドと権限の検査に成功するまでの時間です。Linux の生成・ローカルレジストリへの公開・読み戻しを経た sparse tar を BGZF に再圧縮し、元の tar ストリームの SHA-256 が同一であることを確認しています。各行は順序を入れ替えた 3 組の中央値です。イメージ配布と初期化用イメージ・カーネルはループバック、AI のパッケージ・プラグイン取得は実ネットワークを使用しました。

| 同じ起動設定での比較 | 通常の OCI | 準備済み EXT4 | 初回までの短縮率 | 両方の AI CLI が利用可能（通常 → 準備済み） | 記録 |
|---|---:|---:|---:|---:|---|
| workbench の Cargo と rustfmt | 21.04 秒 | 8.86 秒 | 57.9% | — | [生データ](benchmarks/apple-first-command/prepared-workbench.json) |
| Codex（同梱版、on-demand） | 34.52 秒 | 15.89 秒 | 54.0% | 56.43 → 38.08 秒 | [生データ](benchmarks/apple-first-command/prepared-on-demand.json) |
| Codex（毎回更新、latest） | 56.94 秒 | 38.93 秒 | 31.6% | 56.96 → 38.95 秒 | [生データ](benchmarks/apple-first-command/prepared-latest.json) |
| Codex（初回に最新版取得、on-demand-latest） | 36.89 秒 | 20.91 秒 | 43.3% | 59.46 → 43.31 秒 | [生データ](benchmarks/apple-first-command/prepared-current-first.json) |

通常経路では追加の EXT4 アーカイブを取得せず、準備済み経路では元の OCI レイヤーを取得しなかったことを全試行の GET と digest で照合しました。workbench は Cargo 1.100.0 と rustfmt 1.11.0、同梱 Codex は 0.169.0、最新版の Codex は 0.172.0、Claude は 2.1.332 でした。全 AI 試行で両クライアントとフル設定のプラグインを確認しています。

配布元の応答本文は workbench が 949.83 → 975.61 MB（2.7% 増）、AI が 1,043.60 → 1,067.31 MB（2.3% 増）です。これには各回の vminit と 16.15 MB のカーネルを含みます。配布側には通常の OCI オブジェクトに加え、workbench 892.60 MB、AI 984.30 MB の補助アーカイブが必要です。workbench のスナップショット単体の割当は 3.75 → 4.29 GB で、通常経路の圧縮 CAS はこの数字に含めていません。料金とレジストリ側の保持期間は計測していません。

設定も変更して最新版の Codex を先に使う場合、通常の OCI と `latest` の 56.94 秒に対し、準備済み EXT4 と `on-demand-latest` は 20.91 秒（63.3% 短縮）でした。続けて Claude を呼ぶと両方が利用可能になるまで 56.96 → 43.31 秒です。最初の Codex までにゲストが受信した量は 476.37 → 194.27 MB、配布元の応答とゲスト受信を合わせると 1,519.98 → 1,261.58 MB（17.0% 減）です。同じリリースを使い、各設定の 3 回の中央値を比較しています。

同じ Mac でアプリの配布帯域に合計 200 Mbps の上限を設け、workbench を 1 組測定すると、54.59 → 41.28 秒（24.4% 短縮）でした。通常のレイヤー転送中の合計は 200.01 Mbps、準備済みアーカイブの転送中は 195.26 Mbps でした。メタデータの取得や要求間の待ち時間を含むアプリの最初から最後の GET まででは、それぞれ 200.00 Mbps と 191.51 Mbps でした。配布元はループバックで、この試験には公衆回線の遅延や CDN の変動を含みません。[帯域制限付き 1 組の記録](benchmarks/apple-first-command/prepared-200mbps.json)

## Docker Hub からの匿名取得

同じ Mac の新しい Apple ストア・ユーザーホームから、公開 Docker Hub の arm64 オブジェクトを毎回匿名 HTTPS で取得しました。比較中にタグの内容が変わらないよう各イメージを開始前に index digest に固定し、各回の application blob は Docker Hub とその CDN から専用リレー経由で取得しました。カーネルと vminit はローカル HTTP から毎回取得しています。タグを digest に解決する最初の照会と Apple CLI 自体のインストールは計時外です。

補助アーカイブを含む公開前に、当時の `hinoshiba/workbench:latest`（index `408d767c5bfe`、arm64 `3dbf57c19f2e`）も 1 回確認しました。通常の OCI 取得と展開は 38.18 秒、Cargo と rustfmt の利用までは 41.78 秒でした。アプリの HTTP 応答本文は 868.55 MB、最初から最後の GET まで 20.79 秒（334.20 Mbps）です。[公開前の 1 回の記録](benchmarks/apple-first-command/public-before-workbench.json)

### 同じ公開リリースでの比較

Docker Hub の `202648` と `latest` で確認した補助アーカイブ付きインデックスは workbench `ba4f54d67388…`、AI `3f946471a097…` です。通常 OCI の amd64・arm64 と各 provenance の subject が保持されていることを照合しました。公開アーカイブの記載サイズは workbench 892,456,265 B、AI 984,180,657 B です。[公開インデックスと配布ヘッダーの照合](benchmarks/apple-first-command/public-release-index.json)

| 公開リリースからの初回コマンド | 組数 | 通常 OCI | 準備済み EXT4 | 時間の変化 | 記録 |
|---|---:|---:|---:|---:|---|
| 製品の単一 Make で全て直接取得。Cargo と rustfmt | 3 | 73.81 秒 | 32.03 秒 | 56.6% 短縮 | [先の 5 回](benchmarks/apple-first-command/public-direct-workbench-initial.json)・[最終回](benchmarks/apple-first-command/public-direct-workbench-repeat.json) |
| 製品の単一 Make で全て直接取得。毎回更新の Codex とフルプラグイン | 3 | 98.41 秒 | 63.85 秒 | 35.1% 短縮 | [生データ](benchmarks/apple-first-command/public-direct-ai.json) |
| 公開アプリを中継、基盤はローカル配布。Cargo と rustfmt | 3 | 47.68 秒 | 26.73 秒 | 43.9% 短縮 | [生データ](benchmarks/apple-first-command/public-workbench.json) |
| 公開アプリを中継、両条件とも推奨 Kata 全体と GHCR vminit を直接取得。Cargo と rustfmt | 1 | 71.62 秒 | 45.18 秒 | 36.9% 短縮 | [生データ](benchmarks/apple-first-command/public-official-workbench.json) |
| 公開アプリを中継、基盤はローカル配布。最新版の Codex とフルプラグイン | 1 | 76.61 秒 | 80.94 秒 | 5.7% 延長 | [生データ](benchmarks/apple-first-command/public-ai.json) |

3 組の行は順序を入れ替えた中央値です。単一 Make での通常 OCI は 76.43、73.81、59.26 秒、準備済み EXT4 と単独カーネルは 52.90、31.81、32.03 秒でした。サービスとカーネルの準備時間は中央値 16.02 → 2.81 秒です。Docker Hub・Kata・GHCR を含む実通信量の総計はこの直接経路では観測していません。

workbench のアプリ中継で記録した応答本文は 866.88 → 892.48 MB（3.0% 増）です。基盤をローカル配布したときのアプリ GET 区間の中央値は 26.22 → 22.04 秒、実効速度は 264.47 → 323.93 Mbps でした。両条件で推奨 Kata 全体を直接取得した 1 組では、サービスとカーネルの準備が 19.81 → 16.28 秒でした。どちらもネイティブサービス起動直後の状態 JSON に vminit がなく、最初の VM 作成後に期待する GHCR イメージを検証しました。

AI の直接取得は全 6 回で同一の Codex 0.172.0、Claude 2.1.333 とフルプラグインを毎回準備しました。最初の Codex までの通算時間は通常 98.82、86.14、98.41 秒、準備済み 60.15、63.85、64.45 秒でした。続けて Claude を確認した時刻の中央値は 98.44 → 63.88 秒、サービス・カーネルの準備は 19.95 → 2.78 秒、ゲスト受信は 481.61 → 481.57 MB です。

AI のアプリ中継でも同じ両 CLI とフルプラグインを検証しました。両 CLI が利用可能になるまで 76.63 → 80.97 秒、ゲストの受信量は 481.56 → 481.59 MB でした。アプリの応答本文は 960.55 → 984.20 MB、GET 区間は 27.30 → 51.50 秒（281.47 → 152.88 Mbps）、最後のアプリ応答からコマンドまでが 48.07 → 27.69 秒です。この 1 組では転送にかかった時間の差が展開側の短縮を上回りました。

同じ公開リリースで、AI の起動設定も変える比較を別に 1 組行いました。通常 OCI で両 CLI を最初に更新する `latest` は Codex まで 89.68 秒、両方まで 89.70 秒でした。準備済み EXT4 と `on-demand-latest` は最初に呼ぶ Codex まで 40.95 秒（54.3% 短縮）、続けて Claude も使えるまで 63.64 秒（29.1% 短縮）です。各ツールのバージョンとフルプラグインは一致しました。最初のコマンドまでのゲスト受信は 481.55 → 194.16 MB、両方を使った時点では 481.55 → 481.30 MB です。Claude の更新・初期化を初めて呼んだ時点に移しています。[起動設定を変えた 1 組の直接取得](benchmarks/apple-first-command/public-direct-ai-current-first.json)

workbench の直接取得の 6 回目は、作業中の launcher ソースのハッシュが途中で変わり、時間を採用しませんでした。先の 5 回に記録された全ハッシュに一致する `ee9cabf` を独立した checkout に用意し、最後の条件だけを再実行しました。先の 5 回と再実行の記録は元のファイルのまま掲載しています。この workbench の 6 回および公開前の直接取得で記録された `vminitPresentAfterSystemStart` は、当時の計測器が Swift の JSON でエスケープされた文字を正しく読み取れず、取得時点の判定には使用できません。コマンド完了後の vminit の OCI digest と展開済みスナップショットは全回で検証済みです。後続の AI 直接計測では JSON を解析し、全試行でサービス起動直後の状態に vminit がないことを確認しました。

### Screen の公開後検証

後続ビルドで `latest` と `202648` が示すインデックスは workbench `b44cafb96240…`、AI `ccc7dc9ef083…` になりました。通常の公開ワークフローが両アーキテクチャ・provenance を保持して補助アーカイブを公開し、arm64 manifest と subject の対応、BGZF ヘッダーと Content-Length を照合しました。公開したアーカイブのサイズは workbench 892,452,542 B、AI 984,176,368 B です。[公開ワークフロー](https://github.com/hinoshiba/dockerfiles/actions/runs/46536482062)・[中間リリースの公開記録](benchmarks/apple-first-command/screen-intermediate-release-index.json)

Docker Desktop の arm64 イメージで全 29 個の diffID が一致しました。標準設定で Screen 1 セッションに Vim 1 個と Bash 2 個が生存していましたが、ファイルを開いていない Vim のタイトルは初期化後も `[]` で、`vim` を待つ実機テストは 90 秒後に失敗しました。利用者の独自 2 ペイン構成は初回・既存ホーム・再 attach と終了を確認し、一般ユーザーの Vim 描画は 30 状態・698 行で差分がありませんでした。Apple の実ゲストでも同じ Screen セッションの先頭が `vim` から `[]` になり、2 秒後にも戻りませんでした。両イメージの準備済み EXT4、マウント・署名・分離、Docker の振り分けを切り替える 2 通りの指定、終了状態と broker の停止は確認できました。このインデックスでの速度比較は実施していません。名前付きの `make start` が必要なプラットフォーム以外も取得する挙動は別のテストで扱います。[未命名 Vim バッファの回帰記録](https://github.com/hinoshiba/dockerfiles/issues/397)・[名前付き起動での取得範囲](https://github.com/hinoshiba/dockerfiles/issues/399)

#### 修正版での確認

修正版の公開イメージとホスト `637d3b3` を使い、ストア・カーネル・ホームがすべて空の状態から、通常の `make test target=workbench` で Cargo 1.100.0 と rustfmt 1.11.0 が使えるまでを 1 組測りました。通常 OCI と推奨 Kata 全体の取得では **68.91 秒**、準備済み EXT4・検証済み Kata コンポーネント・vminit の先行取得を有効にした経路では **30.29 秒**（56.0% 短縮）でした。サービス・カーネルの準備は 21.74 → 3.86 秒です。開始前後のタグ、インストールしたカーネルと vminit の SHA-256、終了時の専用ストア削除を照合しました。直接取得した全通信量と金額は測定していません。先の公開リリースの 3 組から独立した確認です。[この 1 組の実行記録](benchmarks/apple-first-command/screen-final-workbench-cold.json)

修正を含む workbench の通常公開では amd64・arm64 のビルドとタグ公開が 55 分 13 秒、補助ディスク公開が 1 分 48 秒でした。`latest` と `202648` はともに完全な index `b1c0ea28a75f…` を指しました。arm64 manifest は `c799587c57a3…`、BGZF アーカイブは 892,455,208 B です。AI の index は `ccc7dc9ef083…` でした。[最終リリース](https://github.com/hinoshiba/dockerfiles/actions/runs/46557419068)・[Linux manifest と補助ディスクの照合](benchmarks/apple-first-command/screen-final-release-index.json)

この workbench は、GNU Screen の非 ASCII のウィンドウ名を `vim` と表示し、Vim と NERDTree では元のファイル名を表示します。公開イメージの実 PTY を署名済み iTerm2 3.7.9 に再生し、強制再描画前後のピクセルを比較しました。日本語名のファイルを選択した 91×28 セルでは修正前の Metal 191,384・旧描画方式 190,219 ピクセル、40×24 では 88,418・87,949 が変化しました。修正版はどちらのサイズ・描画方式でも 0 ピクセルでした。標準の 3 ペインを使う別の 91×28 テストも、両描画方式で 122 ピクセルから 0 になりました。[端末記録の SHA-256 と描画結果](benchmarks/apple-first-command/screen-iterm2-render.json)・[日本語名を扱う Screen の改修](https://github.com/hinoshiba/dockerfiles/pull/403)

この公開 workbench の Apple 通常 OCI・準備済み EXT4、Docker Desktop の一般ユーザーで、Vim の 36 状態・758 行がそれぞれ全セル一致しました。Docker 側は UID 1000 で外部ネットワークを無効にし、初期・既存 HOME と標準・独自 Screen 設定の 4 起動を確認しました。Apple 側でも新規 4 起動・保持済み 4 起動で detach・再 attach・終了が成功しました。[描画試験](../tests/screen-vim-grid.sh)・[Docker 実行記録](benchmarks/apple-first-command/screen-final-docker-qa.json)

Apple では公開した workbench と claude-codex の準備済みディスクで、使い捨て SSH 鍵による署名、Docker socket、読み取り専用・書き込み共有、AI のマスク、同時起動の分離と後片付けを確認しました。通常 workbench の実行先 3 通りと 2 通りの無効化指定、コマンドの終了コードと broker の停止も確認済みです。[準備済みディスク試験](../tests/apple_prepared_root_smoke.py)・[workbench の振り分け試験](../tests/workbench-routing-smoke.py)

### Apple CLI が上流から基盤を用意する場合

公式モードは計測後に試行専用サービスの `system property list --format json` を読み、実際に選ばれたバージョンの GHCR vminit、起動直後の取得状況、展開済みスナップショットを照合します。`--vminit` を指定すると、Apple が選んだイメージと一致する場合だけ結果を採用します。ローカルリレーでは、ソースストアとインベントリにある公式 vminit が 1 種類なら自動選択し、複数ある場合は `--vminit` で指定します。準備済みディスクでは、実際に使ったカーネル配布方式、検証したコンポーネントのサイズ、配置したカーネルの SHA-256 を記録します。Apple の推奨バンドルを使った場合はコンポーネントのサイズ欄が `null` になります。

`--official-bootstrap` は新しい HOME・設定・ストアから公式の `container system start --enable-kernel-install` を実行します。初期化用イメージやカーネルをローカルに用意する必要はありません。Apple が推奨する Kata リリースを CLI が取得して標準カーネルを配置します。サービス起動後に vminit がない場合は、通常の VM 作成処理が GHCR から取得・展開します。公式経路で配置されたカーネル・vminit の SHA-256、OCI の各オブジェクトと EXT4 の存在を検証します。独自リレーを通らない上流基盤の実通信バイト数は `null` と記録します。Docker Hub のアプリは匿名リレーを通し、実ゲストのコマンドは前節と同じ方法で測ります。GHCR に対して Apple CLI のログイン登録がないことをホスト名の一覧で確認しています。[Apple の初期化](https://github.com/apple/container/blob/1.0.0/Sources/ContainerCommands/System/SystemStart.swift)・[VM 作成時の vminit 取得](https://github.com/apple/container/blob/1.0.0/Sources/Services/ContainerAPIService/Client/Utility.swift#L121-L146)

補助アーカイブ公開前の通常 OCI（index `05ac22d47714`、arm64 `e5a2d250b22d`）での 1 回は、サービス起動から Cargo と rustfmt まで 79.28 秒でした。サービス起動と推奨カーネルの配置は 13.47 秒、アプリの取得・展開は 55.26 秒、VM の起動とツールの検証は 10.55 秒でした。今回は vminit が VM 作成時に取得されました。Kata 3.28.0 の arm64 配布アーカイブの掲載サイズは 596,775,193 B、配置されたカーネルは 16,151,040 B です。カーネル SHA-256 `2fe4a58d2885…` と公式 vminit `0.33.3` の arm64 manifest `43113e6a2b8a…` は前節の計測で使った基盤と一致します。この間に Docker Hub の通常タグが更新されており、前節の 41.78 秒と直接比較できません。[公式基盤での公開前記録](benchmarks/apple-first-command/public-official-before-workbench.json)・[Kata の配布アーカイブ](https://github.com/kata-containers/kata-containers/releases/tag/3.28.0)

```sh
python3 tests/benchmark-cold-first-command.py --official-bootstrap \
  --case stock workbench hinoshiba/workbench:latest --public stock \
  --samples 1 --output public-official-workbench.json
```

### 製品の Make と公開イメージを直接使う場合

`--direct-product` は各試行で新しい HOME と Apple のデータディレクトリを割り当て、通常の公開タグに対する `make test target=workbench engine=apple` を 1 回実行します。サービス起動から最初のコマンドまで同じタイマーで測ります。通常条件は `apple_rootfs=n`、準備済み条件は `apple_rootfs=y` です。準備済み条件では、製品の起動メッセージで公式 Kata コンポーネントの検証とインストール完了を確認します。Apple CLI の呼び出しは、一時ストアを明示する `--app-root` を検査してから実バイナリに同じ引数を渡します。

補助アーカイブ公開前の index `05ac22d47714` で、通常の Make から全て直接取得する条件を 1 回確認しました。初回コマンドは 64.53 秒、サービス起動と標準カーネルの準備は 14.91 秒でした。インストールされた vminit・カーネル・arm64 イメージは前節と同一でした。[公開前の単一 Make コマンド](benchmarks/apple-first-command/public-direct-before-workbench.json)

アプリも基盤も配布元から直接取得します。各回の前後に公開タグが同じ index digest を指すこと、通常条件の Apple ストアに当該 arm64 レイヤーがあること、準備済み条件に正しい archive digest のテンプレートがあり通常レイヤーを保存していないことを照合します。この経路のアプリ・基盤の実通信量は `null` です。今回の実測では普段の Mac ログインを使い、他の Apple サービスが未登録の時間帯を確保しました。HOME、設定とストアは試行ごとに分離しています。Apple CLI のホスト名だけの一覧（`container registry ls --quiet`）で対象の GHCR・Docker Hub に登録がないことを確認し、起動時に認証情報を渡していません。ネイティブ通信の認証ヘッダーや通信量は観測していません。再現時は他の作業が同じ Apple サービスを使わない専用ログインを推奨します。

```sh
release=hinoshiba/workbench:latest
python3 tests/benchmark-cold-first-command.py --direct-product \
  --case stock workbench "$release" --case prepared workbench "$release" \
  --public stock --public prepared --prepared prepared \
  --samples 3 --output public-direct-workbench.json

ai=hinoshiba/claude-codex:202648
python3 tests/benchmark-cold-first-command.py --direct-product \
  --case stock codex "$ai" --case prepared codex "$ai" \
  --public stock --public prepared --prepared prepared \
  --mode latest --skills full --verify-both --samples 3 --output public-direct-ai.json
```

## 同じ HOME で最新版の AI を繰り返し起動する場合

Apple M1 Pro 上の同じ専用 HOME、Apple ストア、公開イメージ `5773f2c9` を使い、通常の `make target=codex` で毎回別の VM を起動しました。旧版・新版、新版・旧版、旧版・新版の全 3 組で Codex 0.173.0 と Claude Code 2.1.334 の初回コマンドに続いて、同じ 4 プラグインを一般ユーザーとして実行しました。各回の前後に公式 npm の最新版を照合しています。[各試行の記録](benchmarks/apple-first-command/public-ai-warm-package-cache.json)

| 初期化済みストアでの中央値 | 旧版 | 新版 | 削減率 |
|---|---:|---:|---:|
| 両 CLI の初回コマンド完了 | 21.04 秒 | 14.92 秒 | 29.07% |
| 4 プラグインの動作確認完了 | 21.67 秒 | 15.46 秒 | 28.67% |
| 両 CLI 完了までのゲスト受信量 | 374,184,718 B | 726,526 B | 99.81% |

新版の 3 回すべてで、両方のネイティブアーカイブがその時点の SHA-512 と一致し、ホストが保存済みデータを再利用しました。保存した本体と wrapper は計 4 ファイル、349,720,584 B です。同じ版でホストのパッケージ準備処理を別に実行した際は、公開 npm のメタデータを 4 回取得し、応答本文は計 12,949 B でした。アーカイブへの HTTP 要求は 0 回でした。ゲスト受信量にホストの TLS 通信は含まれません。別に HOME・ストアとも空の新版を 1 回起動したところ、両 CLI は 38.15 秒、4 プラグインは 38.65 秒で確認できました。[キャッシュの範囲と無効化](options.md)

## 公開 AI の両 CLI とプラグインの実行時間

### 両方の起動順で計測した第 4 回

2026 年 12 月 2 日、Apple M1 Pro（16 GiB、macOS 26.5.2、Apple container 1.0.0）で、旧版 `d758670` と新版 `5f65dbf` の公開イメージを比較しました。各回とも未登録の Apple サービス、空のイメージストアと HOME から開始し、カーネル、vminit、ルートディスク、npm パッケージ、プラグインを取得しました。旧版は通常の OCI 展開、新版は既定の検証付き XZ ディスクを使います。ネットワークは実際の公開配布元を使い、帯域を制限していません。[事前に固定した起動順と判定条件](https://github.com/hinoshiba/dockerfiles/issues/422#issuecomment-7335594265)・[公開イメージとディスクの digest](benchmarks/apple-first-command/public-ai-current-release.json)

| 起動順（試行順） | 両 CLI の初回コマンド（旧 → 新） | 全プラグインの実行確認（旧 → 新） |
|---|---:|---:|
| Codex 先行 1（旧→新） | 94.86 → 45.32 秒 | 95.36 → 45.82 秒 |
| Codex 先行 2（新→旧） | 103.42 → 38.85 秒 | 103.93 → 39.37 秒 |
| Codex 先行 3（旧→新） | 85.02 → 38.24 秒 | 85.58 → 38.73 秒 |
| **Codex 先行の中央値** | **94.86 → 38.85 秒（59.04% 短縮）** | **95.36 → 39.37 秒（58.72% 短縮）** |
| Claude 先行 1（旧→新） | 85.96 → 38.79 秒 | 86.49 → 39.29 秒 |
| Claude 先行 2（新→旧） | 83.16 → 38.74 秒 | 83.66 → 39.26 秒 |
| Claude 先行 3（旧→新） | 82.93 → 37.45 秒 | 83.47 → 37.95 秒 |
| **Claude 先行の中央値** | **83.16 → 38.74 秒（53.41% 短縮）** | **83.66 → 39.26 秒（53.07% 短縮）** |

Codex 先行は `make test target=codex`、Claude 先行は通常の `make target=claude` です。短縮率は旧版・新版それぞれ 3 回の中央値から求めました。対応する各組の短縮率を先に求めた場合、全プラグイン確認までの短縮率の中央値はそれぞれ 54.74% と 54.54% です。独立した 13 回目は通常の `make target=codex` から新版を起動し、両 CLI の初回コマンドが 38.01 秒、全プラグインの確認が 38.51 秒で完了しました。[Codex 先行の全 6 回](benchmarks/apple-first-command/public-ai-current-codex.json)・[Claude 先行の全 6 回](benchmarks/apple-first-command/public-ai-current-claude.json)・[通常の Codex 起動](benchmarks/apple-first-command/public-ai-current-normal-codex.json)

両 CLI 完了までのゲスト受信量の中央値は両経路とも約 463 MB から約 41 MB に減少しました。ホストによるイメージ・パッケージ取得はこの受信量に含まれません。参考として、旧版で手動指定できた BGZF ディスクの過去の中央値は 59.07 秒でした。その値から今回の Codex 先行の 39.37 秒までは 33.36% 短縮です。こちらは CLI の版と計測日時が異なります。[旧版の手動設定の実測](benchmarks/apple-first-command/public-ai-full-baseline.json)

全 13 回で両 CLI の実際の `--version` が各回の公式 npm の最新版（Codex 0.173.0、Claude Code 2.1.334）と一致しました。続いて一般ユーザーで外部通信を遮断し、両方向の companion、security-guidance のフック、ECC の依存 4 件と同梱スキル 2 件を検査しました。計時は Make の起動直前に開始し、この検査の完了で終了しました。モデルの初回応答、対話式のアカウント設定、請求額は計測していません。[実際に実行した検査](../tests/ai-plugin-probe.py)

新版 7 回で、起動から検証済み EXT4 ディスクが使えるまでに 22.96～30.52 秒かかりました。事前取得したローカル配布元を使って Claude の標準プラグイン 2 件を登録した記録が 7 回、検証済み ECC 依存パッケージを導入した記録が 7 回ありました。ゲストの DNS 再試行とプラグイン登録も短縮し、公開ビルドでは同じ Ubuntu 署名鍵による確認を保ったままミラー障害時に再取得できるようにしました。[ルートディスクの展開](https://github.com/hinoshiba/dockerfiles/pull/407)・[ゲストの DNS とプラグイン登録](https://github.com/hinoshiba/dockerfiles/pull/423)・[署名付きミラーと公開ビルド](https://github.com/hinoshiba/dockerfiles/pull/428)

再現するには、`old_checkout` を `d758670`、`new_checkout` を `5f65dbf` のチェックアウト先に設定し、計測スクリプトのあるリポジトリで次を実行します。両条件とも Make に `apple_rootfs` を渡さず、各リビジョンの公開時の既定値を使います。

```bash
old=hinoshiba/claude-codex:202648@sha256:ccc7dc9ef0830f9f7f44ff6ba6c35329ff98cf7e48d3cdc021edf6951bfc30ba
new=hinoshiba/claude-codex:202648@sha256:5773f2c95b1dc7771950d0c387c8e35ab75ee934b9ad4c62941307dd14c75627
for target in codex claude; do
  foreground=()
  if [[ "$target" == claude ]]; then
    foreground=(--foreground old-default --foreground new-default)
  fi
  python3 tests/benchmark-cold-first-command.py --direct-product \
    --case old-default "$target" "$old" --public old-default --default-delivery old-default \
    --case-checkout old-default "$old_checkout" --checkout "$new_checkout" \
    --case new-default "$target" "$new" --public new-default --default-delivery new-default \
    --prepared new-default --expect-xz new-default "${foreground[@]}" \
    --mode latest --skills full --verify-both --exercise-plugins --trace-stages \
    --samples 3 --output "public-ai-current-$target.json" || exit 1
done
python3 tests/compare-cold-ai.py --minimum-percent 50 public-ai-current-codex.json
python3 tests/compare-cold-ai.py --minimum-percent 50 public-ai-current-claude.json
python3 tests/benchmark-cold-first-command.py --direct-product --checkout "$new_checkout" \
  --case new-default codex "$new" --public new-default --default-delivery new-default \
  --prepared new-default --expect-xz new-default --foreground new-default \
  --mode latest --skills full --verify-both --exercise-plugins --trace-stages \
  --samples 1 --output public-ai-current-normal-codex.json
```

### ゲストの最新版インストールを並行化した第 3 回

Apple M1 Pro（16 GiB、macOS 26.5.2、Apple container 1.0.0）で、旧版 `d758670` と新版 `91c7e94` の公開イメージを計 13 回起動しました。各回とも未登録の Apple サービスと空のイメージストア、カーネル、HOME、npm・AI キャッシュから始めました。2 種類の起動順を事前に分け、イメージ取得から両 CLI の初回コマンド完了までと、さらに全プラグインの実行確認までを計時しました。短縮率は各条件の中央値を比較しています。[事前に固定した条件](https://github.com/hinoshiba/dockerfiles/issues/415#issuecomment-7320147309)・[公開イメージとディスクの digest](benchmarks/apple-first-command/public-ai-guest-release.json)

| 起動順・実行順 | 両 CLI の初回コマンド（旧 → 新） | 全プラグインの確認完了（旧 → 新） |
|---|---:|---:|
| Codex 先行 1（旧→新） | 98.08 → 47.32 秒 | 98.60 → 47.80 秒 |
| Codex 先行 2（新→旧） | 86.34 → 43.85 秒 | 86.86 → 44.35 秒 |
| Codex 先行 3（旧→新） | 86.35 → 44.56 秒 | 86.89 → 45.04 秒 |
| **Codex 先行の中央値** | **86.35 → 44.56 秒（48.40% 短縮）** | **86.89 → 45.04 秒（48.16% 短縮）** |
| Claude 先行 1（旧→新） | 81.66 → 39.07 秒 | 82.22 → 39.54 秒 |
| Claude 先行 2（新→旧） | 83.51 → 44.57 秒 | 84.02 → 45.05 秒 |
| Claude 先行 3（旧→新） | 78.75 → 40.10 秒 | 79.26 → 40.60 秒 |
| **Claude 先行の中央値** | **81.66 → 40.10 秒（50.90% 短縮）** | **82.22 → 40.60 秒（50.62% 短縮）** |

Codex 先行は `make test target=codex`、Claude 先行は通常の `make target=claude` です。別に通常の `make target=codex` から新版を 1 回起動し、両 CLI を 39.61 秒、全プラグインを 40.09 秒で確認しました。各組ごとの全プラグイン短縮率の中央値は Codex 先行で 48.94%、Claude 先行で 48.78% です。旧版で手動選択できた高速設定の過去の中央値 59.07 秒と比べると、今回の両経路の中央値はそれぞれ 23.76%、31.28% 短くなりました。この手動設定の数値は別の試行です。[Codex 先行の全 6 回](benchmarks/apple-first-command/public-ai-guest-codex.json)・[Claude 先行の全 6 回](benchmarks/apple-first-command/public-ai-guest-claude.json)・[通常の Codex 起動 1 回](benchmarks/apple-first-command/public-ai-guest-normal-codex.json)

全 13 回で Codex 0.172.0 と Claude Code 2.1.333 が各時点の公式 npm の最新版と一致しました。一般ユーザーで外部通信を遮断した検査を実行し、両方向の companion、security-guidance の実フック、ECC の依存 4 件、同梱スキル 2 件を確認しました。新版の全 7 回でホストが用意した両方の公式パッケージと 3 件の Git ミラーを使用し、固定版 ECC の依存導入も確認しました。Codex 先行の両 CLI までのゲスト受信量は中央値 453.91 MB から 13.11 MB に減少しました。ホストを含む総転送量、有料モデル応答、請求額は計測していません。

新版の Codex 先行 3 回では、検証済み EXT4 の準備に 31.12 / 22.62 / 22.87 秒、ゲストで両 CLI の導入に 3.79 / 8.83 / 8.85 秒かかりました。Codex 先行は全プラグインまでの半減にあと 1.59 秒を要します。[次の改善 Issue](https://github.com/hinoshiba/dockerfiles/issues/422)

再現するには、`old_checkout` を `d758670`、`new_checkout` を `91c7e94` のチェックアウト先に設定し、計測スクリプトのあるリポジトリで次を実行します。両条件とも Make に `apple_rootfs` を渡さず、各リビジョンの公開時の既定値を使います。

```bash
old=hinoshiba/claude-codex:202648@sha256:ccc7dc9ef0830f9f7f44ff6ba6c35329ff98cf7e48d3cdc021edf6951bfc30ba
new=hinoshiba/claude-codex:202648@sha256:d2d01b0dffa66ebdb692476797740206a1cbecbc9ede197d67505bc30313e6de
for target in codex claude; do
  foreground=()
  if [[ "$target" == claude ]]; then
    foreground=(--foreground old-default --foreground new-default)
  fi
  python3 tests/benchmark-cold-first-command.py --direct-product \
    --case old-default "$target" "$old" --public old-default --default-delivery old-default \
    --case-checkout old-default "$old_checkout" --checkout "$new_checkout" \
    --case new-default "$target" "$new" --public new-default --default-delivery new-default \
    --prepared new-default --expect-xz new-default "${foreground[@]}" \
    --mode latest --skills full --verify-both --exercise-plugins --trace-stages \
    --samples 3 --output "public-ai-guest-$target.json" || exit 1
done
python3 tests/compare-cold-ai.py --minimum-percent 50 public-ai-guest-codex.json
python3 tests/compare-cold-ai.py --minimum-percent 50 public-ai-guest-claude.json
```

### Apple ゲストの初回 DNS を切り分けた測定

公開イメージ `c811bbf3` に開発中のゲストスクリプトを読み取り専用で渡し、各 CLI の名前解決、TLS 接続、SHA-512 照合、npm、インストール先への反映を個別に計時しました。M1 Pro 上に毎回新しいストアと HOME を作り、同じ両バイナリと 4 プラグインの動作を確認しました。[各工程の実測値](benchmarks/apple-first-command/public-ai-first-dns-profile.json)

| ゲストインストーラーの DNS 設定 | Claude の初回名前解決 | Codex の初回名前解決 | 全プラグインまで |
|---|---:|---:|---:|
| 標準・1 回目 | 5,021 ms | 5,021 ms | 46.65 秒 |
| 標準・2 回目 | 6.1 ms | 5.9 ms | 41.43 秒 |
| `single-request-reopen`・1 回目 | 6.5 ms | 6.5 ms | 41.19 秒 |
| `single-request-reopen`・2 回目 | 6.1 ms | 6.2 ms | 40.72 秒 |

遅かった回でも、TLS は約 0.03 秒、各 CLI のネイティブアーカイブのハッシュ照合は約 0.3 秒、npm は各 3 秒前後でした。変更後は、対象のインストーラー内で glibc が A と AAAA の照会を別々のソケットから送信します。別に行った Linux の試験では IPv4・IPv6 両方の回答を確認しました。上の各 2 回は原因を切り分けるための診断で、公開版の短縮率は新旧の公開版を対にした試行で算出します。[実装と IPv4・IPv6 の検証](https://github.com/hinoshiba/dockerfiles/pull/419)

同じ実機で、公開版 `91c7e94` のゲストインストーラーに工程別の計時を加え、最初の DNS 再試行を早める候補を標準・候補・候補・標準の順に比較しました。Codex 0.173.0 と Claude Code 2.1.334、同じ 4 プラグインが 4 回とも動作しました。最初の名前解決は Claude / Codex の順に、標準で 5,050 / 5,046 ms と 7 / 7 ms、候補で 12 / 12 ms と 9 / 9 ms でした。全体は実行順に 47.43、41.93、47.08、49.57 秒でした。各 2 回は工程別の診断値です。[両 CLI の計時とソースの SHA-256](benchmarks/apple-first-command/public-ai-gateway-retry.json)・[初回 UDP 応答を欠落させた Linux 試験と実装](https://github.com/hinoshiba/dockerfiles/pull/423)

### ローカルのプラグイン登録時の SSH 接続

一般ユーザーの空の HOME で、検証済み Git ミラーから Claude の標準プラグイン 2 件を登録した際の通信を確認しました。従来は各登録で Claude 自身が `github.com` を名前解決して TCP/22 に接続しました。公式の HTTPS 優先設定をこの 2 つの子プロセスに限定し、Git の子プロセスにもローカルファイルだけを許可する設定を渡しました。通信可能な Linux ゲストで順序を入れ替えた確認では、登録時間の中央値が 2.23 秒から 1.11 秒になりました。[実装と試験条件](https://github.com/hinoshiba/dockerfiles/pull/430)・[Claude の設定仕様](https://code.claude.com/docs/en/env-vars)

続いて Apple 実機に空のゲストを作り、公開済みディスクに変更後のスクリプトを渡して確認しました。実際の両プラグイン登録で Git のローカルクローンは各 1 回成功し、SSH 子プロセスと TCP/22 接続試行はともに 0 件でした。Codex 0.173.0、Claude 2.1.334、全 4 プラグインも動作しました。この試験には SSH エージェントや個人の鍵を渡していません。[対象プロセスごとの観測記録](benchmarks/apple-first-command/public-ai-local-plugin-ssh.json)

### ホストの起動順とパッケージ引き渡しを変更した第 2 回

2026 年 12 月 2 日（日本時間）、同じ M1 Pro・16 GiB の Mac で、新旧の既定設定を再度 3 組測定しました。Apple container 1.0.0 の未登録サービス、空のストア・HOME・AI キャッシュから毎回始め、`make test target=codex` に配布方法を指定せず、公開イメージの digest を固定しました。両 CLI と全プラグインまでの中央値は **82.31 秒から 42.32 秒へ、48.59% 短縮**しました。今回の旧版中央値の半分は 41.15 秒で、目標まで 1.16 秒を残しました。[各回のハッシュ・時間・先読みの状態](benchmarks/apple-first-command/public-ai-handoff-matched.json)

| 組（実行順） | 旧版・両 CLI | 新版・両 CLI | 旧版・全プラグイン | 新版・全プラグイン | 全プラグインまでの短縮率 |
|---|---:|---:|---:|---:|---:|
| 1（旧→新） | 90.43 秒 | 41.54 秒 | 91.01 秒 | 42.09 秒 | 53.75% |
| 2（新→旧） | 81.79 秒 | 46.77 秒 | 82.31 秒 | 47.29 秒 | 42.55% |
| 3（旧→新） | 80.80 秒 | 41.79 秒 | 81.33 秒 | 42.32 秒 | 47.97% |
| 各条件の中央値 | 81.79 秒 | 41.79 秒 | 82.31 秒 | 42.32 秒 | 48.59% |

両バイナリまでの中央値は 48.90% 短縮、各組から算出した全プラグインまでの短縮率の中央値は 47.97% です。別に記録した旧版の手動 BGZF 設定（59.07 秒）からは 28.37%、前回の XZ 既定設定（49.50 秒）からは 14.52% 短縮しました。全試行で Codex 0.172.0 と Claude 2.1.333 が公開 npm の最新版と一致し、同一の 4 プラグインを実行しました。[旧手動設定の生データ](benchmarks/apple-first-command/public-ai-full-baseline.json)・[前回の既定設定の生データ](benchmarks/apple-first-command/public-latest-default-pair.json)

新版 3 回の XZ 要求は開始後 4.29 / 4.12 / 4.07 秒、検証済み EXT4 の準備は 24.02 / 23.63 / 24.02 秒でした。新たに用意したプラグインのミラーはすべての回で `openai`、`official`、`ecc` の 3 件です。Claude と Codex の npm パッケージは全回で引き渡し前に検証を終え、ホスト側の追加待機は 0.0 秒、ゲスト側でも両方の取り込みを確認しました。ゲストの npm 導入には 4.51 / 9.84 / 4.56 秒かかりました。両 CLI までのゲスト受信量の中央値は 481.60 MB から 17.35 MB に減りました。ホスト側の先読みを含む総受信量や請求額は未計測です。

通常の `make target=claude` から同じ処理を呼ぶ補足試験は、新版、旧版の順に各 1 回実行しました。旧→新で、最初の Claude は 81.58 → 43.94 秒、両バイナリは 81.60 → 43.96 秒、両 CLI と全プラグインは 82.12 → 44.52 秒（45.79% 短縮）でした。この 2 回は上の 3 組に含みません。[通常起動の旧版レシート](benchmarks/apple-first-command/public-ai-handoff-old-foreground.json)・[新版レシート](benchmarks/apple-first-command/public-ai-handoff-new-foreground.json)

再現するには、下の第 1 回のコマンドの `old_checkout` に `d758670`、`new_checkout` に `903b30a` を指定します。本番へマージした `48cc660` と計測ホスト `903b30a` の Git ツリーは同一の `5a254f0964cafea103afa5f0df91a5787a32020e` です。公開 AI は前回と同じ旧 `ccc7dc9e…`、新 `c811bbf3…` で、両方に `latest` と `full` を指定します。[公開イメージの出荷情報](benchmarks/apple-first-command/public-latest-default-release.json)

### XZ 自動選択を出荷した第 1 回

2026 年 12 月 2 日（日本時間）、Apple M1 Pro・16 GiB・macOS 26.5.2・Apple container 1.0.0 で、旧版と新版を AB・BA・AB の順に公開 Docker Hub から直接起動しました。空の HOME・Apple ストアと未登録の Apple サービスから、最新版の両 CLI と 4 プラグインの動作確認までの中央値は **89.32 秒から 49.50 秒へ、44.6% 短縮**しました。今回の既定設定は目標の 50% に届きませんでした。[全 6 回の生データ](benchmarks/apple-first-command/public-latest-default-pair.json)

| `make test target=codex` の既定設定 | 最初の Codex（中央値） | 両 CLI（中央値） | 両 CLI と全プラグインの確認完了（各回） | 確認完了の中央値 |
|---|---:|---:|---|---:|
| 旧版の標準 OCI（`d758670`） | 88.78 秒 | 88.79 秒 | 97.04 / 89.32 / 86.19 秒 | 89.32 秒 |
| 新版の XZ 準備済みディスク（`b1a9b83`） | 48.98 秒 | 48.98 秒 | 56.20 / 41.86 / 49.50 秒 | 49.50 秒 |

両条件とも `apple_rootfs` を指定せず、毎回同じ一般ユーザーで Codex 0.172.0、Claude 2.1.333、同じバージョン・マニフェストの 4 プラグインを確認しました。旧版で手動指定できた BGZF 準備済みディスクの別試行 3 回は中央値 59.07 秒で、今回の新版はそこから 16.2% 短縮しました。各回で公式 Kata カーネルと GHCR の vminit も新規取得し、終了後に試行専用のサービスとストアを削除しました。[旧版の標準・手動設定の生データ](benchmarks/apple-first-command/public-ai-full-baseline.json)

新版は 3 回とも公開 index の XZ ディスク（588,471,900 バイト）を取得しました。要求から検証済みディスクの用意まで 29.48 / 16.76 / 15.33 秒でした。最初の 2 回はホストが用意した両方の npm パッケージをゲストが取り込みました。3 回目はどちらの取り込みも記録されず、通常の npm インストールで両 CLI が使えるまで進みました。ゲストが両 CLI までに受信した量は新版 17.41 / 17.31 / 433.05 MB、旧版 453.64 / 453.64 / 453.67 MB です。このカウンタはホストの先読みやイメージ転送を含みません。WAN 全体の受信量・通信料・モデル利用料は未計測です。公開 `latest` と `202648` の一致、両アーキテクチャの出荷リビジョン、arm64 に対応する両ディスクの digest を確認しました。[出荷レシート](benchmarks/apple-first-command/public-latest-default-release.json)

通常の `make target=claude` でも、同じ新版を空の環境から起動しました。Claude が 43.72 秒、両バイナリが 43.74 秒、全プラグインの確認が 44.25 秒でした。この補足計測は `test` を指定せず、`CLAUDE_CMD` から同じ検証コマンドを実行しています。1 回目のハーネスは終了コード 1 で有効な完了記録を生成できず、詳細な原因は未確定です。新規環境で同じ条件を再実行した 1 回分を掲載します。[通常の Claude 起動の生データ](benchmarks/apple-first-command/public-latest-claude-foreground.json)

`old_checkout` を `d758670`、`new_checkout` を `b1a9b83` のチェックアウト先に設定して再現できます。

```sh
old=hinoshiba/claude-codex:202648@sha256:ccc7dc9ef0830f9f7f44ff6ba6c35329ff98cf7e48d3cdc021edf6951bfc30ba
new=hinoshiba/claude-codex:202648@sha256:c811bbf344e9c82c642384dcbecb2eb0f3d93dcfcfb6e2200851bad60049c59a
python3 tests/benchmark-cold-first-command.py --direct-product \
  --case old codex "$old" --public old --default-delivery old --case-checkout old "$old_checkout" \
  --case new codex "$new" --public new --default-delivery new --prepared new --expect-xz new \
  --checkout "$new_checkout" --mode latest --skills full --verify-both --exercise-plugins \
  --trace-stages --samples 3 --output public-ai-both.json
```

### プラグインの検証内容と旧版の記録

`--exercise-plugins` は空の HOME で Codex と Claude を順に起動し、両バイナリがバージョンを返した時刻と、両 CLI のプラグインを使えた時刻を記録します。後者は一般ユーザーのまま実行します。検証プロセスと子プロセスのインターネットソケットを Linux の seccomp で拒否し、IPv4 と IPv6 の両方で拒否を確認します。Git リポジトリ、各ツールの設定、プラグインの状態は試行専用です。

| 対象 | ゲストで成功を確認する操作 |
|---|---|
| Codex の `cc@sendbird` | `codex plugin list --marketplace sendbird --json` でインストール・有効状態を確認し、同じバージョンの `claude-companion.mjs status --json` を実行 |
| Claude の `codex@openai-codex` | `claude plugin list --json` にユーザー単位の有効なプラグインとして現れることを確認し、`codex-companion.mjs status --json` を実行 |
| Claude の `security-guidance` | 同じ一覧で有効状態を確認し、実際の `UserPromptSubmit` フックが試験用コミットの SHA を記録することを照合 |
| Claude の ECC | 同じ一覧で有効状態を確認し、インストール先から Node.js の `sql.js`、`ajv`、`js-yaml`、`@iarna/toml` をロード |
| 同梱スキル | `readable-code` と `verify-deliverables` の `SKILL.md` を `.agents`、`.claude`、`.codex` の各スキルディレクトリで確認 |

2026 年 12 月 1 日、Apple M1 Pro・16 GiB・macOS 26.5.2・Apple container 1.0.0 で、公開済みのホスト実装 `d758670` と同一の公開 AI イメージを使い、標準 OCI と当時の明示的な高速設定を AB・BA・AB の順で比較しました。各回の開始時には Apple サービスが未登録で、専用のストア、カーネルディレクトリ、HOME、AI キャッシュは空です。Codex 0.172.0 と Claude 2.1.333 は全 6 回で公開 npm の最新版と一致しました。[全 6 回の生データ・プラグインの識別情報](benchmarks/apple-first-command/public-ai-full-baseline.json)

| 当時の公開設定 | 両バイナリまでの中央値 | 全プラグインの確認完了（各回） | 確認完了の中央値 |
|---|---:|---|---:|
| 標準 OCI（`apple_rootfs=n`） | 104.06 秒 | 98.82 / 104.66 / 118.69 秒 | 104.66 秒 |
| 準備済み EXT4（`apple_rootfs=y`） | 58.48 秒 | 56.69 / 59.07 / 60.23 秒 | 59.07 秒 |

この公開版同士の差は 43.6% でした。公開 OCI の arm64 レイヤーは 960,540,888 バイト、準備済みディスクは 984,176,368 バイトです。ゲストの受信量は両 CLI の時点で 453.9〜481.7 MB でした。Mac が Docker Hub、Kata、GHCR から直接受信した通信の総量は未計測です。

各プラグインのバージョン、マニフェストの SHA-256、Claude 側のインストールに記録された Git コミットも照合します。`latest` モードでは両 CLI の出力を公開 npm のバージョンと比較します。Sendbird が利用者に案内する初回の対話設定 `$cc:setup`、認証済みモデルによる応答・レビュー、Claude セッション開始時の追加 SDK 取得は、ここで計時する操作に含めていません。[Sendbird のセットアップ手順](https://github.com/sendbird/cc-plugin-codex#quick-start)

```sh
index=sha256:ccc7dc9ef0830f9f7f44ff6ba6c35329ff98cf7e48d3cdc021edf6951bfc30ba
image="hinoshiba/claude-codex:202648@$index"
python3 tests/benchmark-cold-first-command.py --direct-product \
  --case stock codex "$image" --public stock \
  --case prepared codex "$image" --public prepared --prepared prepared \
  --mode latest --skills full --verify-both --exercise-plugins --samples 3 \
  --output ai-plugins.json
```

別々のホスト実装を交互に比較する場合は、同じコマンドに `--case-checkout stock /path/to/old` と `--case-checkout prepared /path/to/new` を追加します。各試行の前後にホスト側コードのハッシュを照合します。配布方式の既定動作を比較するには、`--default-delivery stock --default-delivery prepared --prepared prepared` を追加します。両方とも Make に `apple_rootfs` を渡さず、stock は通常の OCI、prepared は指定した準備済みディスクの digest を確認します。AI の `--foreground LABEL` は `test` ターゲットも省略し、通常の `make` で同じゲストコマンドを実行します。古いホスト実装 `d758670` で再現するには、上記の `image` を `hinoshiba/claude-codex:202648` とし、`--public-index "$image" "$index"` と `--checkout /path/to/d758670` を指定してください。この方法ではタグが別のイメージへ移動すると計測を中断します。通常 OCI の固定 digest は旧ホスト `d758670` の Apple 実機でも確認しました。Docker Hub で HTTP 404 を返すタグに既存の index digest を付けて起動し、Apple ストアに `docker.io/hinoshiba/claude-codex@sha256:…` として同じ index が保存されたことと、両 CLI の動作を確認しました。

### 公開処理にかかった時間

この版の Workbench と AI の公開では、GitHub Actions のネイティブビルドが amd64 で 5 分 19 秒、arm64 で 6 分 01 秒かかり、両者は並列に進みました。Apple 用ディスクの公開ステップは 9 分 56 秒、ワークフロー作成から成功までは 19 分 11 秒でした。以前に完了した同じ 2 イメージの公開では、amd64 ランナーから両アーキテクチャを構築した Bake ステップに 96 分 03 秒かかりました。これは公開側の実時間で、利用者の初回起動時間、ランナーの請求時間・金額はそれぞれ別の指標です。[ネイティブ並列ビルドと公開](https://github.com/hinoshiba/dockerfiles/actions/runs/46696512265)・[以前の公開ビルド](https://github.com/hinoshiba/dockerfiles/actions/runs/46536482062/job/142263698375)

## 同一の AI ディスクを BGZF と XZ で取得した実機比較

2026 年 12 月 1 日、公開中の AI イメージの準備済みディスクを使い、同じ sparse tar を BGZF と複数ストリームの XZ で配布した場合を Apple M1 Pro で各 1 回測定しました。実機の Apple サービス、ストアと HOME は毎回空にし、400 Mbps 上限の同じローカル HTTP 配布元から実際の製品コード `0e440b3` で取得・復元しました。通常の Kata カーネル・GHCR の vminit、npm とプラグインは各回それぞれの公開配布元から取得しました。ローカルイメージ名では公式イメージ向け npm・Git 先読みを使いません。[HTTP 応答、ディスク digest、各段階の実時間、CLI・プラグインの結果](benchmarks/apple-first-command/ai-disk-codecs-400mbps.json)

| 一般ユーザーの AI ゲストを起動するまでの観測値 | BGZF | XZ |
|---|---:|---:|
| ディスク本体の応答サイズ | 984,176,368 B | 588,406,640 B |
| ディスク本体の実転送速度 | 389.72 Mbps | 399.97 Mbps |
| 本体の要求から検証済み EXT4 テンプレートの公開まで | 20.30 秒 | 12.79 秒 |
| 最初のアプリ要求から両 CLI と全プラグインの確認完了まで | 55.48 秒 | 44.35 秒 |
| 空のサービスから同じ確認完了まで | 78.84 秒 | 75.41 秒 |

アプリの全応答では 984,191,179 → 588,425,771 バイトでした。XZ では本体の転送量が 40.2% 減り、要求から検証済みテンプレートまでが 37.0% 短縮しました。全体の差は 3.42 秒でした。公開基盤の初期化には 22.99 / 30.61 秒、ネイティブの `run` 呼び出しからゲストが CLI のインストールを始めるまでには 8.56 / 5.27 秒を要しました。残りの処理では npm による両 CLI の導入が 7.62 / 7.70 秒、標準 Claude プラグイン完了から ECC の依存関係がそろうまでが 10.21 / 10.25 秒でした。

同じ 2 ファイルを Mac 上に置き、製品版 `90f9ab3` の読込処理で圧縮データの検証から新しい sparse EXT4 の復元・検査までを各 3 回測りました。中央値は BGZF が 5.16 秒、XZ が 6.43 秒で、プロセスの最大常駐メモリの中央値は 50.3 MB と 420.1 MB でした。XZ の 8 並列デコードによるローカル復元は 1.26 秒長く、最大常駐メモリの中央値が約 370 MB 増えました。全 6 回で展開後の tar は 3,774,074,880 バイト、SHA-256 も一致しました。各回は新規プロセスで実行し、OS のファイルキャッシュは制御していません。計時は出力を閉じて EXT4 を検査するまでで、ディスクへの同期書き込みは含みません。[各回の時間・RSS・ハッシュ・実行条件](benchmarks/apple-first-command/ai-disk-local-restore.json)・[実測に使用した再実行スクリプト](benchmarks/apple-first-command/df405-verified-codec-pairs.py)

`--trace-stages` はホストの HTTP 要求、テンプレート公開、APFS クローン、Apple CLI 呼び出し、ゲストの初期化メッセージを時刻と操作名だけで記録します。`--prepared candidate --expect-xz candidate` は XZ の取得と正しい digest のテンプレートを要求し、同一 index の BGZF 取得を検出した場合は失敗します。このオプションを指定した回では全条件で時刻を記録します。ループバック試験では `--publisher-mbps 400`、通常の公開 Make では `--direct-product` を使います。

ホストが npm 先読みの引き渡し状況を出力する版では、`--trace-stages` が `npmSeedHandoff` にパッケージごとの状態、受信済み／予定バイト数、経過時間、ホストが待った秒数を残します。ゲストが実際に取り込んだパッケージは `guestClaudeSeedImported` と `guestCodexSeedImported` で確認できます。`hostPreparedPluginSources` にはホストが用意した Git ミラーの識別子（`openai`、`official`、`ecc`）を記録します。試行が失敗した場合は、指定した出力名に `.failed.jsonl` を付けた別ファイルへ検証段階とエラー種別を追記します。HTTP エラーならステータス、ゲストコマンドの異常終了なら終了コードと各確認項目の成否も残します。失敗した試行は成功レシートと中央値へ加えません。

2026 年 12 月 2 日（日本時間）に、ホスト候補 `24dfc31` と公開 AI `c811bbf3…` で通常の `make target=codex` を 1 回実行しました。開始後 4.29 秒で XZ を要求し、23.92 秒で EXT4 を検証しました。24.86 秒の引き渡し時点で両パッケージは全バイトを受信・検証済みで、追加待機は 0.0 秒でした。ゲストが両方を npm キャッシュへ取り込んだのは 26.52 / 26.53 秒、両バイナリは 47.78 秒、全プラグインは 48.30 秒で確認できました。ゲストの npm 導入に 10.39 秒、両 CLI までのゲスト受信に 44.73 MB を要した、出荷前の独立診断 1 回の記録です。[引き渡し時の実バイト数・各段階のタイムスタンプ](benchmarks/apple-first-command/public-ai-handoff-diagnostic.json)

### npm・Git の先読みを使うゲストの内訳

開発中の `bc8d33c` と旧公開ディスク `ccc7dc9e…` を使い、候補の 6 ファイルを読み取り専用でゲストにマウントしました。この試行だけで旧ディスクの対応ラベルを補い、ECC と Git の実行箇所に時刻用のメッセージを加えました。`apple_rootfs` は無指定です。新規の実ゲストで得た 1 回の診断値で、本番公開前後の比較は別に行います。[先読みを使ったゲストの各時刻・バージョン](benchmarks/apple-first-command/ai-seeded-entrypoint-diagnostic.json)

BGZF の取得開始からテンプレート公開まで 25.46 秒、Apple の `run` からゲストの npm 初期化開始まで 0.83 秒、両 CLI の npm インストールに 5.32 秒を要しました。Claude の標準マーケットプレイス登録から標準プラグインのインストール完了までは 4.19 秒です。ECC は有効リストの照会 0.36 秒、マーケットプレイスの照会 0.37 秒、登録 0.38 秒、実際の `claude plugin install` 5.73 秒、ロックファイルによる `npm ci` 1.07 秒でした。2 つの npm パッケージのゲスト取り込みと 3 つの Git ミラーの実使用を確認しました。

## プラグインの先読みを評価した予備比較

Apple M1 Pro で、通常の OCI レイヤーを毎回新しいストアへ取得し、Codex を先に使ってから同じ VM で Claude も検証しました。各条件 3 回の中央値です。全 9 回で Codex 0.172.0、Claude 2.1.332 とフル設定のプラグインを確認しました。MB は 100 万バイトです。[各試行の時刻・digest・HTTP 応答](benchmarks/apple-first-command/codex-latest.json)

| 起動条件 | 空の状態から Codex | 空の状態から両方 | ゲスト受信（Codex まで） | ゲスト受信（両方まで） |
|---|---:|---:|---:|---:|
| 従来の `latest` | 56.55 秒 | 56.57 秒 | 476.67 MB | 476.67 MB |
| 先読みを試した候補の `latest` | 52.64 秒 | 52.66 秒 | 473.12 MB | 473.12 MB |
| 同じ候補の `on-demand-latest` | 38.12 秒 | 55.75 秒 | 194.73 MB | 473.12 MB |

`on-demand-latest` では、従来の `latest` に比べ、最初の Codex までにゲストが起動後に受信したバイト数が 59.1%、通算時間が 32.6% 減少しました。配布元とゲストの受信を合わせると 1,520.26 MB から 1,238.34 MB で、18.5% 減です。Claude を続けて使用すると両方の準備が必要になります。既定の `latest` 同士の比較では、イメージ取得後の Make 起動から最初の結果までが 27.39 秒と 27.27 秒でした。全体の 3.91 秒差の大部分は取得・展開時間のばらつきです。この検証を受けて、既定のプラグインの先読みは採用せず、公開候補では従来のスクリプトを復元しました。最初の試行中に別のファイル圧縮処理が終了し、途中の約 10 秒間にローカルの単体テストが動きました。ローカル配布元から受信したカーネル・初期化用イメージ・AI イメージの合計はそれぞれ 1,043.60 MB、1,043.61 MB、1,043.61 MB です。

### 最終版で Claude を先に使う順序

先読みを除いた最終版の `on-demand-latest` で、Claude を先に使う順序も 1 組確認しました。従来の `latest` と比べ、Claude とプラグインが使えるまでが 53.46 秒から 48.10 秒、ゲスト受信量が 476.76 MB から 254.73 MB でした。続けて Codex を呼ぶと、両方の完了は 53.48 秒から 55.46 秒になりました。両条件の CLI バージョンとプラグインは一致しました。[Claude 先行の実測](benchmarks/apple-first-command/claude-release.json)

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

公開済みのタグは同じハーネスの `--public` で比較できます。Apple CLI の配布元は専用ループバックですが、リレーは各回の GET を Docker Hub への匿名 HTTPS 要求としてストリーミングし、サイズと SHA-256 を照合します。アプリの blob をローカルに事前取得する処理はありません。比較前にタグを digest に固定し、リレーの HEAD 応答にはそのメタデータを使います。各回の匿名認証、CDN 転送とローカル中継は時間に含まれます。バイト数は成功した OCI オブジェクトとカーネルの応答本文で、HTTP ヘッダー・TLS・認証応答を含みません。カーネルと vminit の配布元は先のローカル条件と共通です。公開レジストリの操作には個人の Docker ログインや Keychain を使用しません。過去の公開リリースを同条件で再計測するには、入力のイメージ参照と完全な index digest を `--public-index IMAGE sha256:…` に指定できます。単一 Make の直接測定では、そのタグが実行前後にも同じ digest を指すことが必要です。

過去の2つの `@sha256:…` を複数回比較する場合は、`--direct-product --public-metadata-cache "$cache_dir"` で計測外の OCI メタデータを再利用できます。専用ディレクトリは `cache_dir=$(mktemp -d)` で作成し、両方の比較に同じ場所を指定します。初回に取得した index と子 manifest の元バイトを保存し、再利用のたびに SHA-256 と descriptor のサイズを照合します。可変タグは毎回レジストリに照会します。各 Make が計測中に使う HOME と Apple ストアは引き続き空から開始します。

```sh
release=hinoshiba/workbench:latest
python3 tests/benchmark-cold-first-command.py \
  --case normal workbench "$release" --case prepared workbench "$release" \
  --public normal --public prepared --prepared prepared \
  --samples 1 --output public-workbench.json
```
