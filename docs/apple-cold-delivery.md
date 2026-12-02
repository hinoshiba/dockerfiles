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

## 同じファイルシステムの圧縮方式を比較する

Issue #362 では通常の Make で作成した arm64 イメージの各 gzip レイヤーを展開し、元の config に記載された全 `rootfs.diff_ids` と照合してから zstd レベル 3 または無圧縮で再エンコードしました。コマンド、設定、権限、レイヤー順と展開後の内容は各方式で同一です。Docker Desktop 上で zstd 版の両イメージを読み込み、ネットワークを無効にした複合イメージ試験にも成功しました。

| workbench の方式 | レイヤーの合計 | 取得＋展開のパイロット実測 |
| --- | ---: | ---: |
| gzip | 866,817,172 B | 18.62 秒、28.99 秒 |
| zstd | 752,378,651 B | 24.55 秒、31.61 秒 |
| 無圧縮 | 3,316,441,088 B | 30.80 秒 |

Apple ライブラリの新規ストアで、1 回目は gzip → zstd、2 回目は無圧縮 → zstd → gzip の順で計測しました。zstd は転送バイト数を 13.2% 削減しました。Apple container 1.0.0 の展開処理は zstd レイヤーを一時ファイルに展開し、進捗計算と EXT4 作成がそのファイルをそれぞれ読みます。展開完了までの短縮がこの比較で再現しなかったため、通常の OCI リリースは gzip を使用します。[Apple の EXT4 展開実装](https://github.com/apple/containerization/blob/0.33.3/Sources/Containerization/Image/Unpacker/EXT4Unpacker.swift)

リリース側で展開済み EXT4 を生成する手順と追加容量は、[Apple 向けルートファイルシステムの配布](apple-rootfs-publication.md) を参照してください。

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
