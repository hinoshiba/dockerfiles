# Apple Silicon でのイメージ取得・展開

workbench を取得し、その直後に同じストアへ AI イメージを追加するケースを測定します。端末の既存ストアは読み取り専用の配布元として扱います。各試行で空の転送先を作成し、Apple の `ImageStore.pull` で取得した後、`EXT4Unpacker` でゲスト用ファイルシステムを作成します。専用の HTTP サーバーは `127.0.0.1` にだけバインドし、対象の OCI index、arm64 manifest、config、layers だけを返します。[ImageStore](https://github.com/apple/containerization/blob/0.33.3/Sources/Containerization/Image/ImageStore/ImageStore.swift) [Apple container の展開設定](https://github.com/apple/container/blob/1.0.0/Sources/Services/ContainerImagesService/Server/SnapshotStore.swift#L34-L47)

取得・展開に続いて実際の VM を起動するベンチマークでは、カーネル、初期化用イメージ、空のユーザーホームでのツール準備も計時します。[空のストアとホームから最初のコマンドまで](apple-cold-first-command.md)

## 実測結果

2026 年 12 月 1 日（JST）に Apple Silicon、macOS 26.5.2、Apple container 1.0.0 で測定しました。本番と同じ Buildx Bake の 1 回のビルドで両イメージを作成すると、workbench 導入後に AI イメージを追加する受信量は 931.74 MB から 174.35 MB へ **81.3% 減少**しました。空のストアへの 2 本合計では 1,800.22 MB から 1,041.18 MB へ **42.2% 減少**しました。通常の Make ビルドは AI 追加が 57.3% 減、2 本合計が 29.7% 減でした。MB は 100 万バイトです。[各試行の生データと OCI digest](apple-cold-delivery-results.json)

| イメージの作成方法 | 試行数 | workbench の受信 | AI 追加の受信 | 2 本の合計 |
|---|---:|---:|---:|---:|
| 変更前の Apple 検証用イメージ | 3 | 868.48 MB | 931.74 MB | 1,800.22 MB |
| 候補を通常の Make で作成 | 3 | 866.84 MB | 398.28 MB | 1,265.12 MB |
| 候補をそれぞれ独立した空のビルド環境で作成 | 1 | 866.83 MB | 398.28 MB | 1,265.12 MB |
| 本番と同じ Buildx Bake で両方を作成 | 1 | 866.83 MB | 174.35 MB | 1,041.18 MB |

| イメージの作成方法 | workbench 取得 | workbench 展開 | AI 取得 | AI 展開 | 2 本の取得・展開合計 |
|---|---:|---:|---:|---:|---:|
| 変更前 | 1.48 秒 | 26.85 秒 | 1.78 秒 | 27.61 秒 | 57.66 秒 |
| 通常の Make | 1.27 秒 | 26.75 秒 | 0.63 秒 | 28.38 秒 | 57.06 秒 |
| 独立したビルド環境 | 1.28 秒 | 27.46 秒 | 0.62 秒 | 28.40 秒 | 57.76 秒 |
| 同時 Buildx Bake | 1.35 秒 | 16.86 秒 | 0.51 秒 | 25.13 秒 | 43.86 秒 |

3 試行の各列は中央値です。最終列は各試行の 4 区間を合計してから中央値を求めました。2 本の合計時間は変更前が 37.12〜58.14 秒、通常の Make が 53.50〜57.38 秒でした。転送した本文サイズは同じ条件の全試行で一致しました。近距離の配布では展開が時間の大半を占め、通常の Make による合計時間の中央値の差は 0.60 秒でした。

Bake 条件は、公開ワークフローと同じ 2 ターゲットをローカルの Buildx で同時に解いた arm64 成果物です。Apple container 1.0.0 へ複数タグの OCI tar を読み込む際は、外側の `index.json` で同じイメージを参照するタグを `:bake` の 1 件に絞りました。元 tar と Apple ストアの全 blob（workbench 35 件、AI 25 件）についてバイト列と SHA-256 が一致し、manifest、provenance、全 layer を照合できました。[公開用の Bake ワークフロー](../.github/workflows/publish_group.yml)

## 再現方法

本計測では Swift 6.3.3 を使用しました。Apple container と Swift のある Mac で、各条件で比較する Linux arm64 イメージを事前に Apple のストアに用意します。`--scratch` には sparse file を扱える APFS 上のディレクトリを指定します。Swift の初回ビルドは依存パッケージをダウンロードします。計測自体の通信先はループバックのみです。

```sh
scratch=$(mktemp -d)
swift build --package-path tests/cold-oci --scratch-path "$scratch/build" \
  --cache-path "$scratch/cache" --security-path "$scratch/security" --config-path "$scratch/config" \
  --only-use-versions-from-resolved-file --configuration release --jobs 3
python3 tests/benchmark-cold-oci.py --binary "$scratch/build/release/ColdOCI" --scratch "$scratch" \
  --pair baseline localhost/workbench:apple-acceptance localhost/claude-codex:apple-acceptance \
  --pair make localhost/workbench:native-acceptance localhost/claude-codex:native-acceptance \
  --trials 3 --min-free-gib 8 --output cold-oci-results.json
python3 tests/benchmark-cold-oci.py --binary "$scratch/build/release/ColdOCI" --scratch "$scratch" \
  --pair bake localhost/df-bake-accept/workbench:bake localhost/df-bake-accept/claude-codex:bake \
  --trials 1 --min-free-gib 8 --output cold-bake-results.json
```

Apple のデータを別の場所に置いている場合は、`--source-blobs` にそのストアの `content/blobs/sha256` を指定します。転送先のコンテンツと展開したファイルは自動削除されます。再計測に使うビルド成果物は `$scratch` に残ります。

## 指標の読み方

- 取得時間は、Apple ライブラリが HTTP でイメージを解決し、必要な blob を同時 3 件まで取得して、ローカルの転送先ストアに確定するまでです。接続と HTTP ヘッダーの処理も取得時間に含みます。転送バイト数はソケットに書き込んだレスポンス本文の合計です。
- 展開時間は、Apple container 1.0.0 と同じ最小論理容量 512 GiB の sparse EXT4 イメージを作成する時間です。進捗用ヘッダー走査を有効にしています。展開直後にディスク上の割当バイト数も取得します。各スナップショットを個別に片付け、圧縮 blob は条件内の 2 本目まで保持します。[EXT4Unpacker](https://github.com/apple/containerization/blob/0.33.3/Sources/Containerization/Image/Unpacker/EXT4Unpacker.swift)
- 各条件の 2 本を処理した後、転送先の index、manifest、config、全 layer のサイズと SHA-256 を元の descriptor と照合します。既存の Apple サービスを停止したり、キャッシュを削除したりする手順はありません。[OCI Image Layout](https://github.com/opencontainers/image-spec/blob/v1.1.1/image-layout.md)
- 結果はローカル配布元からの取得と展開を表します。レジストリ認証、WAN、共有サービスの XPC、VM の初回起動、料金は計測対象外です。3 試行の比較では、試行ごとに変更前と通常の Make の実行順を入れ替えました。ホストのメモリ・ディスクキャッシュは通常動作のままです。

## 公開 Workbench の OCI 取得を 3 並列と 6 並列で比較する

Apple M1 Pro と署名済み Apple container 1.7.1 で、毎回空の HOME とストアから、同じ Linux arm64 Workbench を取得しました。対象は `hinoshiba/workbench:202648@sha256:2978a19b2965a9909390d6b65951bddb6dd61cd4df3ba89d1439ac34d3a1381c` で、gzip 30 層・859,098,300 B です。ネイティブ pull の直後、通常の `make test target=workbench engine=apple apple_rootfs=n` で非 root の Cargo と rustfmt を起動しました。完走した全回でカーネルの SHA-256、ユーザー UID、Cargo 1.100.0、rustfmt 1.11.0、後片付けを確認しました。[対象マニフェスト・レイヤー内訳](https://github.com/hinoshiba/dockerfiles/issues/572#issuecomment-7376062652)

| 試行順 | 同時取得数 | 展開開始通知まで（秒） | 通知後の pull（秒） | pull 全体（秒） | ストア準備開始からコマンド終了まで（秒） |
| --- | ---: | ---: | ---: | ---: | ---: |
| 1 | 3 | 27.018 | 21.483 | 48.501 | 63.676 |
| 2 | 6 | 17.799 | 24.795 | 42.594 | 51.548 |
| 3 | 6 | 18.237 | 14.191 | 32.428 | 41.336 |
| 4 | 3 | 22.123 | 19.045 | 41.168 | 53.359 |
| 5 | 3 | 22.009 | 22.711 | 44.720 | 55.039 |
| 6 | 6 | — | — | — | Docker Hub の匿名 pull 枠で層の取得前に HTTP 429 |
| 6 再試行 | 6 | 17.973 | 18.087 | 36.060 | 48.702 |

完走した各 3 回の中央値は、pull が 44.720 秒から 36.060 秒（19.4% 短縮）、ストア準備開始からコマンド終了までが 55.039 秒から 48.702 秒（11.5% 短縮）でした。取得数を増やしても、Apple は全 blob の取得後にマニフェスト順で展開します。展開開始の時刻は CLI の進捗通知による推定です。RSS、費用、ランチャーによるローカルの `--help` 照会時間はこの比較では測っていません。[初回5試行と HTTP 429](https://github.com/hinoshiba/dockerfiles/issues/572#issuecomment-7376114733)・[再試行と中央値](https://github.com/hinoshiba/dockerfiles/issues/572#issuecomment-7376397880)・[Apple の取得・展開順](https://github.com/apple/container/blob/1.7.1/Sources/ContainerCommands/Image/ImagePull.swift)

通常の Make 自体を比較する場合は、準備済みディスクを持たない同じ公式 index を両条件に固定します。次のコマンドでは `reference` に `hinoshiba/workbench:<週タグ>@sha256:<index digest>`、`stock` と `candidate` に比較する checkout の絶対パスを設定します。計測には Apple サービスを専有できる Mac が必要です。各条件の Make は空の HOME とストアで既定の配布方法を選びます。`--foreground` の Workbench は `daemon=n` で起動し、Cargo・rustfmt を確認してからゲストを終了・削除します。結果 JSON の `delivery`、`confirmedIndex`、カーネルの情報、`makeTarget` を確認できます。

```sh
python3 tests/benchmark-cold-first-command.py \
  --case base workbench "$reference" --case candidate workbench "$reference" \
  --case-checkout base "$stock" --case-checkout candidate "$candidate" \
  --direct-product --public base --public candidate \
  --default-delivery base --default-delivery candidate \
  --foreground base --foreground candidate --trace-stages --samples 3 \
  --output /tmp/workbench-foreground.json
```

同じ M1 Pro で、通常の Make 起動についても 6 組、計 12 回測定しました。上記の公式 Workbench index を固定し、各回空の HOME とストアから公開レジストリ経由で取得しました。6 並列対応前後の各 checkout を同じ計測器から呼び、準備済みディスクがない場合の既定の OCI 取得、検証済み Kata カーネル、非 root の Cargo・rustfmt、終了後のストアとサービスの解放を確認しました。[各回のタイムスタンプ・生の経過時間・対象コミット](benchmarks/workbench-oci-pull-concurrency.json)

| 試行順 | 組内の実行順 | 初回コマンド（3 並列、秒） | 初回コマンド（6 並列、秒） | pull 呼び出しから run 呼び出し（3 並列、秒） | 同（6 並列、秒） |
| --- | --- | ---: | ---: | ---: | ---: |
| 前半 1 | 3 → 6 | 45.808 | 49.758 | 35.753 | 40.290 |
| 前半 2 | 6 → 3 | 50.531 | 41.593 | 37.380 | 31.608 |
| 前半 3 | 3 → 6 | 56.486 | 55.680 | 45.116 | 42.605 |
| 後半 1 | 6 → 3 | 53.541 | 55.129 | 44.201 | 40.695 |
| 後半 2 | 3 → 6 | 57.179 | 40.260 | 47.199 | 31.339 |
| 後半 3 | 6 → 3 | 60.184 | 48.979 | 46.364 | 39.900 |

Make 実行から初回コマンド確認までの中央値は前半 50.531 → 49.758 秒、順番を反転した後半 57.179 → 48.979 秒でした。6 組全体では 55.013 → 49.368 秒で 10.26% 短縮し、6 組中 4 組で速くなりました。pull 呼び出しから VM の run 呼び出しまでの中央値は、前半で 37.380 → 40.290 秒、後半で 46.364 → 39.900 秒、全体で 44.659 → 40.095 秒でした。ネットワークやホストのファイルキャッシュによる変動を含む、1 台での観測です。使用メモリと料金は測定していません。

## Workbench のどの転送が最後まで残るか

公開 `202648@sha256:be7383e7dae41353bdcf60013a0fa0fab77e4dc348a82675ca72c9fa3e841919` の通常の arm64 OCI は gzip 29 層、合計 857,060,931 B です。最大は Rust の 301,106,019 B（35.1%）、次いで共通パッケージと Docker CLI の 157,915,776 B（18.4%）です。Apple container 1.0.0 の通常の pull は既定で 3 件を同時取得し、取得済みの各層をマニフェスト順で EXT4 に適用します。[Apple の取得処理](https://github.com/apple/containerization/blob/0.33.3/Sources/Containerization/Image/ImageStore/ImageStore%2BImport.swift)・[EXT4 の展開処理](https://github.com/apple/containerization/blob/0.33.3/Sources/Containerization/Image/Unpacker/EXT4Unpacker.swift)

M1 Pro 上で公開 OCI の Rust レイヤーを tar のファイル境界で 4 分割し、ほかの 28 層をそのまま使いました。分割した 72,380 エントリーを元の順序でつなぐと公開版の未圧縮 SHA-256 に一致します。配布元をループバックに置き、各回空の転送先で取得と EXT4 展開を行いました。以下は順序を入れ替えた各 4 回の中央値で、合計は各回の取得と展開を足してから求めています。[測定条件・各回の結果](benchmarks/workbench-layer-order.json)

| 通常 OCI | 圧縮層の合計 | 取得 | EXT4 展開 | 取得から展開完了まで |
|---|---:|---:|---:|---:|
| 公開版 | 857.06 MB | 1.23 秒 | 26.72 秒 | 27.96 秒 |
| Rust を 4 分割 | 850.01 MB | 1.28 秒 | 27.47 秒 | 28.74 秒 |

再圧縮後は約 7 MB 小さくなりました。展開を含む合計は公開版が 17.68〜28.51 秒、分割版が 15.71〜29.09 秒で、分割による一貫した短縮は観測できませんでした。EXT4 の展開結果は 135,547 パスを比較し、フォーマッタが作る `lost+found` の更新時刻以外は、ファイル内容・権限・リンクとも一致しました。

同じ Rust レイヤーを含む以前の公開版でも、最大レイヤーの完了後に待ち時間がありました。Docker Hub を中継した通常 OCI の 3 試行では、最初のイメージレイヤー取得から Rust の受信完了までが 10.72〜12.74 秒、最後のレイヤーの受信完了までが 22.30〜23.34 秒でした。末尾 9 層の合計は 7,858 B でした。別の合計 200 Mbps に制限した試行では取得中の実効速度が 199.995 Mbps に達しており、同じバイト数を取得する時間はほぼ回線速度で決まりました。[公開配布元の各応答時刻](benchmarks/apple-first-command/public-workbench.json)・[帯域制限下の記録](benchmarks/apple-first-command/prepared-200mbps.json)

末尾 15 層の 24,802 B を 1 層の 18,419 B にまとめた候補も調べました。ループバック配布元の各応答に一律 200 ミリ秒の遅延を加え、順序を入れ替えて各 2 回計測すると、要求数は 33 回から 19 回、取得時間の中央値は 3.89 秒から 2.86 秒になりました。展開を含めた合計は公開版が 17.94 秒と 29.46 秒、まとめた版が 23.59 秒と 29.19 秒でした。EXT4 内のテンプレート用ディレクトリ 3 個で更新時刻も変わったため、このまとめ方は採用しませんでした。[模擬遅延を含む全試行](benchmarks/workbench-layer-order.json)

そこでテンプレートのレイヤーを残し、末尾 9 層の起動スクリプトだけを 1 層にまとめました。展開後の 135,547 パスを照合し、フォーマッタが生成する `lost+found` の更新時刻以外は一致しました。同じ模擬遅延下の各 2 回で要求数は 33 回から 25 回、取得時間の中央値は 3.89 秒から 3.27 秒に減りました。展開まで含むと公開版は 24.46 秒と 29.51 秒、集約版は 28.84 秒と 29.01 秒でした。小さいレイヤーの集約で通信の往復を減らせる一方、この条件で合計時間の一貫した短縮は確認できませんでした。[スクリプト集約試験の記録](benchmarks/workbench-layer-order.json)

### 既定の Apple 起動で受信するディスク

この公開タグで既定の Apple 配布経路を使い、ホストの Python が XZ に対応している場合、ランチャーは 541,623,984 B の準備済みディスクを取得します。圧縮前 16 MiB 単位の独立した 210 ストリームを受信しながら最大 8 並列で展開し、アーカイブの SHA-256 を検証してからディスクを VM に渡します。12 月 3 日の M1 Pro での公開回線試験では、空のストアと HOME から Cargo・rustfmt の確認まで 19.27 秒、ディスクの取得要求から検証済みテンプレートの完成まで 12.53 秒でした。これは `make test target=workbench engine=apple` で SSH・Docker ソケットを無効にした 1 回の値です。[Apple 向けディスクの形式](apple-rootfs-publication.md)・[試行の時刻と環境](benchmarks/workbench-layer-order.json)

既定の XZ ディスクについては、同じ公開 blob を 1 回の GET で受け取る方法と、2 本の HTTPS 接続で 8 MiB ずつ範囲取得する方法を比較しました。各回、新しいプロセスと空のテンプレートキャッシュで受信し、同じデコーダで展開・検証しました。圧縮アーカイブの digest、復元後の sparse extent の配置と内容は全試行で一致しました。実行順を入れ替えた 3 組の結果では、取得開始からディスクの検証完了までの中央値が 10.54 秒から 10.86 秒、プロセスの最大常駐メモリの中央値が 331 MB から 357 MB、ディスク本体の GET 数が 1 回から 65 回になりました。この区間にはメタデータ解決と VM 起動を含めていません。[各回の秒数・メモリ使用量・検証ハッシュ](benchmarks/workbench-layer-order.json)

既定の配布経路から最初のコマンドまでの計測は、リポジトリのルートから次のように再実行できます。専用ストアを使う試験なので、Apple サービスの未登録状態と空き容量を開始前に確認します。

```sh
ref='hinoshiba/workbench:202648@sha256:be7383e7dae41353bdcf60013a0fa0fab77e4dc348a82675ca72c9fa3e841919'
python3 tests/benchmark-cold-first-command.py --direct-product \
  --case stock workbench "$ref" --public stock --prepared stock \
  --expect-xz stock --default-delivery stock --trace-stages \
  --samples 1 --output workbench-cold.json
```

## 同じファイルシステムの圧縮方式を比較する

Issue #362 では通常の Make で作成した arm64 イメージの各 gzip レイヤーを展開し、元の config に記載された全 `rootfs.diff_ids` と照合してから zstd レベル 3 または無圧縮で再エンコードしました。コマンド、設定、権限、レイヤー順と展開後の内容は各方式で同一です。Docker Desktop 上で zstd 版の両イメージを読み込み、ネットワークを無効にした複合イメージ試験にも成功しました。

| workbench の方式 | レイヤーの合計 | 取得＋展開のパイロット実測 |
| --- | ---: | ---: |
| gzip | 866,817,172 B | 18.62 秒、28.99 秒 |
| zstd | 752,378,651 B | 24.55 秒、31.61 秒 |
| 無圧縮 | 3,316,441,088 B | 30.80 秒 |

Apple ライブラリの新規ストアで、1 回目は gzip → zstd、2 回目は無圧縮 → zstd → gzip の順で計測しました。zstd は転送バイト数を 13.2% 削減しました。Apple container 1.0.0 の展開処理は zstd レイヤーを一時ファイルに展開し、進捗計算と EXT4 作成がそのファイルをそれぞれ読みます。展開完了までの短縮がこの比較で再現しなかったため、通常の OCI リリースは gzip を使用します。[Apple の EXT4 展開実装](https://github.com/apple/containerization/blob/0.33.3/Sources/Containerization/Image/Unpacker/EXT4Unpacker.swift)

リリース側で展開済み EXT4 を生成する手順と追加容量は、[Apple 向けルートファイルシステムの配布](apple-rootfs-publication.md) を参照してください。

### Apple container 1.7.1 のストリーミング展開

Apple container 1.7.1 が利用する Containerization 0.54.0 は、zstd を固定長の入出力バッファで復号して tar リーダーに渡します。以前の一時 tar が不要になったため、同じ公開 Workbench を Apple M1 Pro・macOS 26.5.2 で再測定しました。通常の OCI 経路を使用します。[Apple の zstd 実装](https://github.com/apple/containerization/blob/0.54.0/Sources/ContainerizationArchive/ZstdArchiveSource.swift#L32-L85)・[EXT4 への適用順](https://github.com/apple/containerization/blob/0.54.0/Sources/Containerization/Image/Unpacker/EXT4Unpacker.swift#L99-L140)

公開 index `2978a19b…` の arm64 マニフェスト `5652ba44…` に含まれる 30 層を、順序・設定 JSON・tar バイト列を保って zstd 1.5.7 レベル 3 に変換しました。各 gzip と再復号した zstd の SHA-256 が同じ位置の DiffID に一致しました。配布レイヤーは 859,098,300 B から 752,792,457 B に減少（12.4%）し、展開 tar の合計は 3,273,754,112 B でした。最大の Rust 層だけで gzip 301,106,019 B、zstd 260,338,995 B、展開後 1,482,395,648 B です。[全層のハッシュ・バイト数と各試行](benchmarks/workbench-oci-zstd.json)

毎回空の HOME と Apple ストアを起動し、バージョン別の公式 VM init・カーネル・同じ arm64 イメージをループバック HTTP で配信しました。各試行で受信した descriptor とディスクを確認し、通常の `make test` で非 root ユーザーの Cargo、rustfmt、sudo、Vim 用ディレクトリを確認しました。配布元ファイルを事前にハッシュ検証し、Mac のページキャッシュには手を加えていません。帯域制限は全アプリレイヤーの合算で、WAN の往復遅延や Docker Hub の応答待ちは含みません。

| Apple CLI | 配布帯域 | 形式 | 回数 | HTTP 応答期間 | 取得＋EXT4 展開 | 空の状態から最初のコマンド完了 |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| 1.7.1 | ループバック無制限 | gzip | 3 | 1.54 秒 | 16.53 秒 | 19.41 秒 |
| 1.7.1 | ループバック無制限 | zstd | 3 | 1.33 秒 | 23.77 秒 | 27.13 秒 |
| 1.7.1 | 200 Mbps | gzip | 2 | 34.37 秒 | 56.50 秒 | 59.75 秒 |
| 1.7.1 | 200 Mbps | zstd | 2 | 30.12 秒 | 52.40 秒 | 55.53 秒 |
| 1.0.0 | ループバック無制限 | gzip | 1 | 1.54 秒 | 28.02 秒 | 31.58 秒 |
| 1.0.0 | ループバック無制限 | zstd | 1 | 1.32 秒 | 25.57 秒 | 28.43 秒 |

時刻は各形式の中央値です。HTTP 応答期間は配布元が最初のアプリ応答を開始してから最後の応答を送り終えるまでです。取得＋展開は公式 `container image pull` 呼び出し全体、最初のコマンド完了は専用ストアの起動直前からゲスト検査完了までです。1.0.0 は各 1 回の互換性確認です。

1.7.1 の 200 Mbps 条件では、zstd にするとコマンド完了が 4.22 秒（7.1%）短縮しました。無制限では 7.72 秒（39.8%）長くなり、転送量の削減は両条件での起動短縮につながりませんでした。通常 OCI は gzip を継続します。既定の準備済み EXT4 は別の転送経路です。

比較を再実行するには、対象の index・arm64 マニフェスト・config・レイヤーと VM init がある `source_store`、作業用ディレクトリ `scratch`、対象 CLI に対応する公式 `kernel` と `vminit` を指定します。サービスが停止している専用の Apple Silicon ログインで実行してください。帯域制限下では最後のコマンドに `--publisher-mbps 200` を加えます。

```sh
published_index=sha256:2978a19b2965a9909390d6b65951bddb6dd61cd4df3ba89d1439ac34d3a1381c
python3 tests/prepare-workbench-zstd.py \
  --source-blobs "$source_store/content/blobs/sha256" \
  --index "$published_index" --output "$scratch/publisher"

python3 tests/benchmark-cold-first-command.py \
  --case gzip workbench local/workbench:gzip --case zstd workbench local/workbench:zstd \
  --inventory "$scratch/publisher/inventory.json" --inventory-blobs "$scratch/publisher/blobs/sha256" \
  --source-store "$source_store" --kernel "$kernel" --vminit "$vminit" \
  --scratch "$scratch" --samples 3 --output "$scratch/results.json"
```

## 準備済み workbench ディスクの圧縮サイズと復元時間

M1 Pro・macOS 26.5.2 で、workbench の準備済み EXT4 を格納する同じ GNU sparse tar（3,557,447,680 B）を比較しました。元の gzip は 878,342,974 B、下表の基準は同じ tar を配布形式の BGZF にしたものです。圧縮は各 1 回で、CPU 秒は user と sys の合計です。復元は毎回新しいプロセスで全バイトの SHA-256 を照合し、2 回の中央値を示します。[計測値・ハッシュ・並列復元の再現手順](https://github.com/hinoshiba/dockerfiles/issues/395)

| 形式と Mac 上の復元方法 | 配布サイズ | BGZF 比 | 圧縮の実時間 / CPU 秒 | 復元＋照合 |
|---|---:|---:|---:|---:|
| BGZF（配布形式） | 892,603,868 B | 基準 | 未計測 | 未計測 |
| Zstandard 1.5.7、追加の `zstd` コマンド | 636,932,028 B | 28.6% 減 | 19.70 秒 / 37.52 | 3.33 秒 |
| XZ 5.8.3、macOS 標準の `compression_tool` | 514,396,760 B | 42.4% 減 | 379.40 秒 / 756.44 | 28.18 秒 |
| 同じ XZ、システムの liblzma を使う試作（最大 4 スレッド・384 MiB） | 514,396,760 B | 42.4% 減 | 同上 | 8.03 秒 |

配布サイズの差（bit）を公開試験で測った 323.93 Mbps で割ると、転送だけの短縮は Zstandard 6.31 秒、XZ 9.34 秒です（200 Mbps なら 10.23 秒、15.13 秒）。この試算には展開と VM 起動を含めていません。公開回線で実際に計測した現行 BGZF とカーネル取得改善による初回起動は 73.81 秒から 32.03 秒でした。Mac への追加依存と圧縮・復元の時間を考慮して BGZF を継続します。[公開回線の起動試験](apple-cold-first-command.md)

手元の準備済みディスクの gzip パスを `ROOTFS_GZ` に設定し、空のディレクトリで実行します。gzip を一段展開すると sparse tar が得られます。

```sh
gzip -dc < "$ROOTFS_GZ" > rootfs.tar
bgzip -l 4 -@ 4 -c < rootfs.tar > rootfs.tar.bgz
zstd -q -9 --long=26 -T2 -c < rootfs.tar > rootfs.tar.zst
xz -T2 --block-size=64MiB --memlimit-compress=800MiB --lzma2=preset=6,dict=16MiB -c < rootfs.tar > rootfs.tar.xz
wc -c rootfs.tar*
shasum -a 256 rootfs.tar
gzip -dc < rootfs.tar.bgz | shasum -a 256
zstd -q --long=26 -dc < rootfs.tar.zst | shasum -a 256
/usr/bin/compression_tool -decode -a lzma < rootfs.tar.xz | shasum -a 256
```

### AI ディスクの ARM64 BCJ フィルター

公開 AI ディスクの XZ ストリーム 226 個を、M1 Pro の liblzma 5.4.3 で既存の 16 MiB 境界・LZMA2 preset 5・CRC64 のまま再圧縮しました。基準の全ストリームで公開 SHA-256 を再現し、両方式から同一の 3,774,894,080 B を復元しています。復元＋SHA-256 は既存の 8 並列リーダーを使ったローカルファイル各 3 回の中央値です。[測定条件・各回の結果](https://github.com/hinoshiba/dockerfiles/issues/440)

| 方式 | 配布サイズ | 圧縮 CPU 秒 | 復元＋SHA-256 |
|---|---:|---:|---:|
| 現行 LZMA2 | 588,811,660 B | 649.68 | 5.17 秒 |
| ARM64 BCJ ＋ LZMA2 | 565,768,788 B | 631.05 | 5.10 秒 |

3.91% の削減は 323.93 Mbps 換算で転送約 0.57 秒に相当します。XZ 5.2.10 の実デコーダーは新フィルターを拒否しました。旧クライアントへの配布を続けると、完全な追加アーカイブには 565.77 MB が必要です。有利な 81 フレームだけを配る場合も追加保存は 296.79 MB、転送短縮の試算は約 0.69 秒でした。この条件では現行形式を継続します。[XZ の BCJ フィルター仕様](https://tukaani.org/xz/man/xz.1.html)

### macOS で公開 XZ ディスクを展開するときのメモリ

M1 Pro（メモリ 16 GiB、macOS 26.5.2、Apple Python 3.9.6）で、同じ公開ディスクを変更前・変更後・変更後・変更前の順に取得しました。各回、新しいホストプロセスと空のテンプレートキャッシュを使っています。各フレームの展開先をあらかじめ確保して macOS の liblzma で CRC64 を検証すると、プロセスの最大常駐メモリ（RSS）の中央値が Workbench で 15.4%、AI で 25.4% 減りました。下表の時間はメタデータ解決後、検証済みテンプレートの確定までです。[各回の時間・RSS・SHA-256](benchmarks/apple-first-command/macos-xz-restore.json)

| 公開イメージ | 変更前の最大 RSS | 変更後の最大 RSS | 変更前の取得・展開 | 変更後の取得・展開 |
| --- | ---: | ---: | ---: | ---: |
| Workbench（541,555,888 B） | 375.6 MiB | 317.9 MiB | 10.71 秒 | 11.01 秒 |
| Claude / Codex（588,858,396 B） | 407.5 MiB | 303.9 MiB | 11.42 秒 | 11.52 秒 |

全 8 回で OCI SHA-256 と EXT4 の形式を検証し、計測後に sparse extent の位置・長さと全データの SHA-256 が新旧で一致することも確認しました。先行試験で並列数を 8 から 6 に減らすと、旧 AI ディスクのローカル取得・展開が 5.77 秒から 7.28 秒になりました。公開回線の 1 フレーム先読みと細分化も、安定した高速化につながりませんでした。製品は従来の並列数と XZ 形式を維持し、システムのデコーダーを利用できない場合は Python 標準の実装を使います。[liblzma の単一ストリーム展開 API](https://tukaani.org/xz/liblzma-api/container_8h.html)

Mac で同じ計測を行うには、比較する checkout のパスと対象の公開 index を指定します。結果の `seconds` は公開メタデータ解決を含み、`templateSeconds` は上表と同じ区間、`peakRSSBytes` はホストプロセスの最大 RSS です。

```sh
python3 -B docs/benchmarks/apple-first-command/measure-xz-restore.py "$CHECKOUT" \
  'hinoshiba/workbench:202648@sha256:0ed0b903111102f5f482f7991aaa77baba308a86f4421d03d75fcad741358116'
```
