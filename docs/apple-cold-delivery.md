# Apple Silicon でのイメージ取得・展開

workbench を取得し、その直後に同じストアへ AI イメージを追加するケースを測定します。端末の既存ストアは読み取り専用の配布元として扱います。各試行で空の転送先を作成し、Apple の `ImageStore.pull` で取得した後、`EXT4Unpacker` でゲスト用ファイルシステムを作成します。専用の HTTP サーバーは `127.0.0.1` にだけバインドし、対象の OCI index、arm64 manifest、config、layers だけを返します。[ImageStore](https://github.com/apple/containerization/blob/0.33.3/Sources/Containerization/Image/ImageStore/ImageStore.swift) [Apple container の展開設定](https://github.com/apple/container/blob/1.0.0/Sources/Services/ContainerImagesService/Server/SnapshotStore.swift#L34-L47)

## 実測結果

Apple Silicon、macOS 26.5.2、Apple container 1.0.0 で、2026 年 12 月 1 日（JST）に測定しました。通常の Make ビルドを使った候補では、AI イメージを追加するための受信量が 931.74 MB から 398.28 MB へ **57.3% 減少**しました。空のストアへの 2 本合計では 1,800.22 MB から 1,265.12 MB へ **29.7% 減少**しました。MB は 100 万バイトです。[各試行の生データと OCI digest](apple-cold-delivery-results.json)

| イメージの作成方法 | 試行数 | workbench の受信 | AI 追加の受信 | 2 本の合計 |
|---|---:|---:|---:|---:|
| 変更前の Apple 検証用イメージ | 3 | 868.48 MB | 931.74 MB | 1,800.22 MB |
| 候補を通常の Make で作成 | 3 | 866.84 MB | 398.28 MB | 1,265.12 MB |
| 候補をそれぞれ独立した空のビルド環境で作成 | 1 | 866.83 MB | 398.28 MB | 1,265.12 MB |

| イメージの作成方法 | workbench 取得 | workbench 展開 | AI 取得 | AI 展開 | 2 本の取得・展開合計 |
|---|---:|---:|---:|---:|---:|
| 変更前 | 1.48 秒 | 26.85 秒 | 1.78 秒 | 27.61 秒 | 57.66 秒 |
| 通常の Make | 1.27 秒 | 26.75 秒 | 0.63 秒 | 28.38 秒 | 57.07 秒 |
| 独立したビルド環境 | 1.28 秒 | 27.46 秒 | 0.62 秒 | 28.40 秒 | 57.76 秒 |

3 試行の各列は中央値です。最終列は各試行の 4 区間を合計してから中央値を求めました。2 本の合計時間は変更前が 37.12〜58.14 秒、通常の Make が 53.50〜57.38 秒でした。転送した本文サイズは同じ条件の全試行で一致しました。近距離の配布では展開が時間の大半を占め、通常の Make による合計時間の中央値の差は 0.60 秒でした。

## 再現方法

Apple container と Swift 6.2 以降がある Mac で、比較する 4 本の Linux arm64 イメージを事前に Apple のストアに用意します。`--scratch` には sparse file を扱える APFS 上のディレクトリを指定します。Swift の初回ビルドは依存パッケージをダウンロードします。計測自体の通信先はループバックのみです。

```sh
scratch=$(mktemp -d)
swift build --package-path tests/cold-oci --scratch-path "$scratch/build" \
  --cache-path "$scratch/cache" --security-path "$scratch/security" --config-path "$scratch/config" \
  --only-use-versions-from-resolved-file --configuration release --jobs 3
python3 tests/benchmark-cold-oci.py --binary "$scratch/build/release/ColdOCI" --scratch "$scratch" \
  --pair baseline localhost/workbench:apple-acceptance localhost/claude-codex:apple-acceptance \
  --pair make localhost/workbench:native-acceptance localhost/claude-codex:native-acceptance \
  --trials 3 --min-free-gib 6 --output cold-oci-results.json
```

Apple のデータを別の場所に置いている場合は、`--source-blobs` にそのストアの `content/blobs/sha256` を指定します。転送先のコンテンツと展開したファイルは自動削除されます。再計測に使うビルド成果物は `$scratch` に残ります。

## 指標の読み方

- 取得時間は、Apple ライブラリが HTTP でイメージを解決し、必要な blob を同時 3 件まで取得して、ローカルの転送先ストアに確定するまでです。HTTP のヘッダーとファイルシステムキャッシュを含む実行時間を計測します。転送バイト数はソケットに書き込んだレスポンス本文の合計です。
- 展開時間は、Apple container 1.0.0 と同じ最小論理容量 512 GiB の sparse EXT4 イメージを作成する時間です。進捗用ヘッダー走査を有効にしています。展開直後にディスク上の割当バイト数も取得します。各スナップショットを個別に片付け、圧縮 blob は条件内の 2 本目まで保持します。[EXT4Unpacker](https://github.com/apple/containerization/blob/0.33.3/Sources/Containerization/Image/Unpacker/EXT4Unpacker.swift)
- 各条件の 2 本を処理した後、転送先の index、manifest、config、全 layer のサイズと SHA-256 を元の descriptor と照合します。既存の Apple サービスを停止したり、キャッシュを削除したりする手順はありません。[OCI Image Layout](https://github.com/opencontainers/image-spec/blob/v1.1.1/image-layout.md)
- 結果はローカル配布元からの取得と展開を表します。レジストリ認証、WAN、共有サービスの XPC、VM の初回起動、料金は計測対象外です。試行ごとに baseline と candidate の実行順を入れ替えます。ホストのメモリ・ディスクキャッシュは通常動作のままです。
