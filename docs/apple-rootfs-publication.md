# Apple 向けの展開済みルートファイルシステムの配布

workbench と claude-codex のリリースでは、Buildx Bake が作成した Linux arm64 イメージから、Apple 端末に配布できる sparse EXT4 ディスクを作ります。OCI レイヤーを合成する処理をリリース側で 1 回実行し、選択した Mac は圧縮ディスクを取得して VM ごとに複製できます。

## リリースから追跡する

1. 公開対象の workbench・claude-codex を、同じ Git コミットと週タグで amd64 と arm64 のネイティブ Linux ランナーに振り分けます。各ランナーは両イメージの共有ステージを 1 回の Bake でビルドし、結果を digest で登録します。公開ジョブは両アーキテクチャの manifest とそのビルド来歴を照合して OCI index を組み立てます。展開済みディスクの作成にもこの index digest を渡します。[Docker の分散ビルド手順](https://docs.docker.com/build/ci/github-actions/multi-platform/)・[GitHub のネイティブランナー](https://docs.github.com/en/actions/reference/runners/github-hosted-runners)
2. `skopeo copy --preserve-digests` で、その index が指す arm64 manifest とレイヤーを取得します。Linux 上の `umoci unpack` がレイヤー順、whiteout、所有者、パーミッション、拡張属性を適用します。イメージ内のプログラムの実行は不要です。
3. `mke2fs -d` で sparse EXT4 を生成し、`e2fsck -fn` で整合性を検証します。Apple container 1.0.0 の元のディスクと同じ論理容量 512 GiB、4 KiB ブロック、256 バイト inode を使います。GNU sparse PAX 1.0 に実データのある領域を記録し、HTSlib の bgzip（レベル 4、4 スレッド）で圧縮します。BGZF の各ブロックは最大 64 KiB で、通常の gzip でも順に復元できます。[HTSlib の BGZF 形式とコマンド](https://www.htslib.org/doc/bgzip.html)
4. 公開済み arm64 manifest を `subject` とする OCI artifact manifest を作成します。その descriptor を元の index に追加し、同一リリースの `latest` と週タグを更新します。通常のプラットフォーム選択では Docker が従来の Linux イメージを取得します。元の index digest と各プラットフォームの digest でも直接取得できます。[OCI manifest の subject と artifactType](https://github.com/opencontainers/image-spec/blob/v1.1.1/manifest.md) [BuildKit の provenance の格納](https://docs.docker.com/build/metadata/attestations/attestation-storage/)

既定ブランチへの push が重なると、初回の公開で対象イメージの組み合わせ、`.github` の内容、イメージ選定に使う2つの Python スクリプトの内容が同じ場合に限り、GitHub Actions が待機中の古い呼び出しを取り消します。実行中の公開は最後まで続きます。残った呼び出しが公開ロックを取得すると、その時点の既定ブランチから両アーキテクチャのビルド、来歴の検証、タグと Apple ディスクの公開を行います。Workbench 単独と AI との同時公開は別々に待機します。週次更新、手動実行、失敗ジョブの再実行、ディスク修復もそれぞれの公開手順を維持します。[GitHub Actions の待ち行列](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency)

GitHub は呼び出し元と同じコミットの再利用ワークフローを実行します。公開ソースを選ぶ前に、公開経路のワークフローまたはイメージ選定スクリプトが更新されていた場合、古い呼び出しはタグの更新前に停止します。これらを変更した push は新しい定義で両イメージを公開します。すでにソース選択に成功した run の `gh run rerun --failed` はそのソースと元の記録を再利用します。タグが別のリリースに進んでいた場合は、通常のタグ検証が古い run による上書きを止めます。手動で公開をやり直すには、`gh workflow run build_cron.yml --ref master` で現在の定義を指定します。[再利用ワークフローのリビジョン](https://docs.github.com/en/actions/how-tos/reuse-automations/reuse-workflows)

公開時に `mke2fs` が新規の疎ファイルの領域を解放できると、inode テーブルを初期化済みとして記録し、ゲストの初回書き込みマウントでのゼロ書き込みを省けます。M1 Pro 上の Linux で、公開と同じ 512 GiB・3,355 万 inode の試験用ディスクを 180 秒マウントしたところ、仮想ブロックデバイスへの書き込みは 8,590,249,984 B から 36,864 B になりました。両方の backing ファイルの実割り当ては 10,158,080 B でした。領域解放に対応しないファイルシステムでは従来どおりゲストが初期化します。[実測条件・ファイル属性の検証](https://github.com/hinoshiba/dockerfiles/issues/448)

Workbench と AI の新しい公開インデックスには、BGZF と同じ sparse tar を 16 MiB ごとに独立した XZ ストリームに圧縮したディスクも含まれます。配布前に XZ を全て展開し、元の tar のバイト数と SHA-256 を照合します。元の arm64 manifest、BGZF の digest、各 XZ ストリームの圧縮サイズは OCI manifest に記録されます。index に埋め込んだ XZ manifest のサイズと digest も検証します。Python 標準の `lzma` が利用できる Mac はこれを最大8並列で展開します。以前のランチャーや `lzma` を含まない Python は BGZF を使い、使用可能な BGZF テンプレートが既にある場合はそれを再利用します。[XZ ファイル形式](https://tukaani.org/xz/xz-file-format.txt)・[OCI の埋め込み descriptor](https://github.com/opencontainers/image-spec/blob/v1.1.1/descriptor.md#embedded-content)

公開準備時の M1 Pro の比較では、3,774,074,880 B の sparse tar を格納した BGZF は 984,176,368 B、XZ は 588,406,640 B でした。互換用 BGZF に加えて XZ を保存するため、このイメージではレジストリの追加保存量が約 588 MB、XZ 作成が約 176 秒（4並列）です。ローカルのファイルから EXT4 を復元して全バイトの SHA-256 を計算する時間は BGZF が 5.25 秒（2回の中央値）、XZ が 6.79 秒（8並列で1回）でした。フルプラグイン込みのコールド起動は[初回コマンドの実測](apple-cold-first-command.md)で条件ごとに確認できます。


### Workbench の XZ 配布コスト

Apple M1 Pro、macOS 26.5.2、Apple container 1.0.0 で、公開 Workbench の同じ BGZF から XZ を作成しました。元と再展開後の sparse tar はともに 3,558,072,320 バイトで、SHA-256 は `58ec5651e6266cddfa9eb038bc8bf91ef4c3c151e8e3f9dafec7539044623b27` でした。XZ の生成と再展開による一致確認には 169.12 秒かかりました。互換用 BGZF に加えてレジストリに保存するサイズは、このリリースで 541,371,152 バイトです。新規 Mac へのアーカイブ転送量は 1 回につき 351,243,059 バイト減ります。

| 条件 | BGZF | XZ |
|---|---:|---:|
| アーカイブサイズ | 892,614,211 B | 541,371,152 B |
| 400 Mbps のローカル配布元、空の VM で最初の Workbench コマンドまで（2 回ずつの中央値） | 23.95 秒 | 16.65 秒 |
| ローカルファイルから検証・EXT4 復元（3 回ずつの中央値） | 5.07 秒 | 6.89 秒 |
| ローカル復元プロセスの最大常駐メモリ（同上） | 50.6 MiB | 424.9 MiB |

400 Mbps の計測では順序を入れ替え、サービス起動前から Cargo・rustfmt の実行と Vim 設定への書き込み権限の確認までに 30.47% 短縮しました。各条件で HOME と Apple ストアを作り直し、ホストの kernel・vminit 配布元も揃えています。ローカルファイルの試験は圧縮データの SHA-256、展開後の tar、EXT4 を確認する処理です。OS のファイルキャッシュは制御していません。高速なローカル取得では BGZF の復元が 1.81 秒速い結果でした。回線速度による逆転点は計測していません。[VM 実行・HTTP 受信量](benchmarks/apple-first-command/workbench-codec-pair.json)・[ローカル復元とメモリ](benchmarks/apple-first-command/workbench-local-restore.json)

再現には測定時の `37ebec2` のチェックアウトと、Apple CLI の正規カーネル・vminit を持つ専用ストアを用意します。以下の `tests_dir` は本書があるリビジョンの `docs/benchmarks/apple-first-command` の絶対パスです。最初の2コマンドは元の公開アーカイブを digest で照合し、テスト用のディレクトリに両形式と OCI インデックスを作成します。

```sh
checkout=/path/to/37ebec2
fixture=$(mktemp -d)
python3 "$tests_dir/prepare-workbench-codec-pair.py" "$checkout" "$fixture" fetch
python3 "$tests_dir/prepare-workbench-codec-pair.py" "$checkout" "$fixture" encode
python3 "$checkout/tests/benchmark-cold-first-command.py" \
  --checkout "$checkout" --source-store "$source_store" \
  --inventory "$fixture/inventory.json" --inventory-blobs "$fixture/blobs" \
  --case bgzf workbench localhost/workbench:bgzf --case xz workbench localhost/workbench:xz \
  --prepared bgzf --prepared xz --expect-xz xz --publisher-mbps 400 \
  --samples 2 --output "$fixture/workbench-codec-pair.json"

patch -o "$fixture/verify-workbench.py" "$tests_dir/df405-verified-codec-pairs.py" \
  < "$tests_dir/workbench-local-inputs.patch"
python3 "$fixture/verify-workbench.py" --repo "$checkout" --bgzf "$fixture/output/snapshot.tar.gz" \
  --xz "$fixture/output/snapshot.tar.xz" --frames "$fixture/frames.json" \
  --scratch "$fixture" --output "$fixture/workbench-local-restore.json"
```

タグから通常のイメージと補助成果物を確認できます。

```sh
docker buildx imagetools inspect docker.io/hinoshiba/workbench:latest
oras manifest fetch docker.io/hinoshiba/claude-codex:latest |
  jq '.manifests[] | {digest,platform,artifactType,annotations}'
```

Apple 用の識別子は `application/vnd.hinoshiba.apple-rootfs.v1` です。descriptor の `io.hinoshiba.apple-rootfs.subject` と artifact 内の `subject.digest` は同じ arm64 manifest を指します。Docker 通常利用の際には、追加のディスクを取得する必要はありません。

各アーキテクチャの Bake は、対象ごとの `containerimage.digest`（`sha256:` と小文字の16進数64桁）を小さな JSON に記録します。公開ジョブは両方の記録を同じコミット・週・実行 ID と照合し、全ターゲットが揃った段階でタグを更新します。過去の2イメージ同時公開では、来歴情報を含む Bake JSON が137,740文字（UTF-8 で137,772バイト）となり、環境変数1個に設定したため Ubuntu のランナーでシェルを起動できませんでした。現在のダイジェスト入力は1対象71バイトです。[当該 GitHub Actions 実行](https://github.com/hinoshiba/dockerfiles/actions/runs/46520937516/job/142209274137)

## コストと検証

同じ展開済み tar を使った Linux arm64 の検証で、workbench の追加 blob は 892.60 MB（Linux 上のディスク実割当 3.56 GB）、claude-codex は 984.30 MB（同 3.77 GB）でした。通常の gzip で圧縮した試作では 878.34 MB と 968.77 MB で、BGZF による増加はそれぞれ 1.62%、1.60% です。両方式を再展開して tar 全体の SHA-256 が一致することを確認しました。

M1 Pro 上の Linux arm64 VM で、通常 gzip 版の取得・生成・検査・ローカル公開には 88 秒、89 秒かかりました。そこから BGZF への変換を測った別試験は 28.73 秒、30.23 秒でした。公開ジョブでは最初から BGZF を生成します。公開にかかった時間は GitHub Actions の該当ステップで確認できます。

同一の arm64 manifest に対しては、生成スクリプト、ファイルシステム設定、使用するツールの版から計算した recipe digest が一致する既存の成果物を再利用します。週タグの更新中に処理が止まった場合は、元の index と追加済み descriptor を照合して再開します。

通常の OCI は workbench と AI イメージ間で多くのレイヤーを共有します。展開済みディスクはイメージごとに 1 本あるため、両イメージを追加する利用ではそれぞれのディスクの取得と保存が必要です。CI では両者を順に作り、対象ごとに一時領域を解放します。[共有レイヤーで配布した場合の測定](apple-cold-delivery.md)

Linux の開発・CI 環境でファイルの意味を検証するには、`umoci`、`e2fsprogs`、GNU tar、`bgzip`（Ubuntu では `tabix`）、Python 3 のある環境で次を実行します。UID/GID、setuid、hardlink、symlink、拡張属性、Linux capability、whiteout、ディスクの論理サイズと実割当を、2 層の OCI fixture から再展開して照合します。

```sh
sudo python3 tests/apple-rootfs-metadata-smoke.py
```

### APFS 上での sparse ディスクの実使用量

展開時にファイルを最終論理サイズまで sparse のまま広げてから、公開アーカイブが指定した範囲だけに書き込みます。M1 Pro の APFS 上で同じ公開 AI ディスク（XZ 588,811,660 B、論理 512 GiB）を毎回新しいファイルに展開しました。旧・新、新・旧、旧・新の 3 組で、旧版の物理使用量は 3,816,816,640 / 3,825,172,480 / 4,285,071,360 B、新版は 3 回とも 3,808,444,416 B でした。中央値で約 16 MiB、最大で約 455 MiB の余分な割り当てを削減しました。ローカル展開の中央値は 6.20 秒から 5.89 秒でした。CPU やストレージ負荷によって変動します。全 276 範囲のデータを連結した SHA-256 と最終論理サイズを全回照合しました。[試行条件と実測](https://github.com/hinoshiba/dockerfiles/issues/434)

## 公開中の通常 OCI と準備済みディスクの初回起動時間

2026年12月3日に Apple M1 Pro、Apple container 1.7.1 で、同じ arm64 manifest の Claude/Codex を、ディスク追加の前後に相当する2つの公開 index digest から起動しました。各試行は Apple サービス停止、空のイメージストア、空の HOME から、通常の前景 Make で開始しました。両条件とも同じ Kata カーネルを22,315,303バイトの検証済みコンポーネントから取得しました。各行は順序を入れ替えた3組の中央値です。

| 最初の CLI | 両コマンド完了（通常 OCI → ディスク） | 短縮率 | 全4プラグインの検査完了（通常 OCI → ディスク） |
| --- | ---: | ---: | ---: |
| Codex | 75.397 → 38.616 秒 | 48.78% | 75.917 → 39.118 秒 |
| Claude | 72.195 → 38.722 秒 | 46.36% | 72.751 → 39.203 秒 |

コマンド開始までにゲストが受信した量は、両順序で約464 MBから約41 MBに減りました。Mac がレジストリから受信したイメージやホストで先行取得したパッケージの転送量は別です。表は公開中に選ばれる2つの配布経路の比較です。すでにディスクを利用している利用者向けの追加高速化は別に追跡しています。計測は通常使用中の Mac で実施し、Claude 先行の通常 OCI 1回はローカルの回帰テストと一時重なりました。[Codex 先行の全試行](benchmarks/apple-security-2026-12-03/release-window-codex.json)・[Claude 先行の全試行](benchmarks/apple-security-2026-12-03/release-window-claude.json)・[追加高速化の追跡](https://github.com/hinoshiba/dockerfiles/issues/487)

表は `python3 tests/compare-cold-ai.py docs/benchmarks/apple-security-2026-12-03/release-window-codex.json --old canonical --new prepared` で再計算できます。Claude 先行には `release-window-claude.json` を指定します。

## 公開済みイメージのディスク配布を再開する

通常の multi-arch OCI index が先に `latest` と週タグに反映され、`volumes` が各イメージの検証済みディスクを順に追加します。この間、空のストアで `apple_rootfs=auto` を使う利用者は通常の OCI を取得できます。`apple_rootfs=y` は補助ディスクがないタグで終了します。以前の完成済みリリースを使う必要がある場合は、記録済みの補助付き index digest を指定できます。

| 本番リリース（2026-12-02、UTC） | canonical promotion ステップ完了 | Workbench 両タグ完了 | AI 両タグ完了 |
| --- | ---: | ---: | ---: |
| #450 | [09:55:18](https://github.com/hinoshiba/dockerfiles/actions/runs/46854715061/job/143371967163) | [10:02:18（7分00秒後）](https://github.com/hinoshiba/dockerfiles/actions/runs/46854715061/job/143372173039) | [10:09:24（14分06秒後）](https://github.com/hinoshiba/dockerfiles/actions/runs/46854715061/job/143372173039) |
| #466 | [10:48:19](https://github.com/hinoshiba/dockerfiles/actions/runs/46863542041/job/143403190923) | [10:55:01（6分42秒後）](https://github.com/hinoshiba/dockerfiles/actions/runs/46863542041/job/143403441065) | [11:01:24（13分05秒後）](https://github.com/hinoshiba/dockerfiles/actions/runs/46863542041/job/143403441065) |

終了は各ターゲットの `Published Apple root volumes for ...` 行で確認しました。これは配布先で両タグを読み戻した後の時刻です。開始は2イメージをまとめて promote したステップの完了時刻で、各タグの最初の書き換えはそれより前です。配布途中の index を直接観測していない利用者の待ち時間は、取得時点によって異なります。

障害時は、まず該当する run のジョブ結果と、配布先の2タグを読み取ります。以下の変数にはその run の ID とサマリーに記載された UTC の週を入れます。ORAS 1.4 と jq を使います。

```sh
gh run view "$RUN_ID" --json jobs --jq '.jobs[] | [.name, .status, .conclusion] | @tsv'
for image in hinoshiba/workbench hinoshiba/claude-codex; do
  for tag in latest "$BAKE_WEEK"; do
    ref="$image:$tag"
    index=$(oras manifest fetch --descriptor "$ref" | jq -er '.digest') || exit 1
    printf '%s %s\n' "$ref" "$index"
    oras manifest fetch "$image@$index" | jq -ce '{
      canonical: .annotations["io.hinoshiba.apple-rootfs.source-index"],
      arm64: [.manifests[] | select(.platform.os == "linux" and .platform.architecture == "arm64") | .digest],
      disks: [.manifests[] | select(.artifactType != null) | {artifactType, digest}]
    }' || exit 1
  done
done
```

通常の index だけのタグでは `canonical` が null、`disks` が空になります。現在の完成済みリリースでは2タグの digest が一致し、`canonical` は promote のサマリーにある元の index digest、`disks` には BGZF と XZ が並びます。旧リリースには BGZF のみのものがあります。

両アーキテクチャの公開後に Apple ディスクの配布が止まった場合は、該当する GitHub Actions 実行で `gh run rerun <run-id> --failed` を使います。`volumes` ジョブは公開済みの index digest と同じソースからディスク配布を再開します。

workbench を含む公開を手動で修復するときは、`promote` ジョブのサマリーにある週タグと各ターゲットの統合済み OCI index digest を使います。以前の単一ビルダーのリリースでは、成功した Bake の build record の週タグと `Result` を参照してください。

```sh
gh workflow run repair_apple_rootfs.yml --ref master \
  -f release_week="$BAKE_WEEK" -f workbench_digest="$WORKBENCH_INDEX" \
  -f ai_digest="$AI_INDEX"
```

Workbench だけを配布した回は `-f ai_digest=...` を省きます。通常配布と同じキューに入り、選んだ全イメージの `latest` と元の週タグを検証してからディスクの配布を開始します。同じ index・ディスクで一部のタグまで更新できていれば続きから処理します。新しい公開によってタグが別の index に進んでいれば停止します。その場合は現在の配布に対応する Bake の記録を確認してください。

手動 repair は既定ブランチのレシピを使います。一部更新済みタグのレシピまたは元の index が一致しないときは preflight が停止します。元の run で `volumes` のみ失敗している場合は、先にその run の再実行を選びます。AI 単独リリースも元の run の再実行で修復できます。完了後、上の読取りを繰り返して両タグと canonical を照合します。

ORAS 1.4 が入った環境では、次のコマンドで手順を試せます。試験は専用の小さいアーカイブを用意し、実際の ORAS、preflight、publisher を使って Workbench の2つのタグ更新の間で中断します。別リリースに移った AI の週タグでの拒否、正しい入力での再開、完了後の再実行、子 manifest と補助形式の保持を検査します。通常は一時 OCI layout を利用します。CI は同じ試験を一時レジストリに対して実行します。

```sh
python3 tests/apple-rootfs-repair-smoke.py
# 使い捨てのローカルレジストリを用意した場合
python3 tests/apple-rootfs-repair-smoke.py --registry-port "$PORT"
```

## 新しい Mac ストアで VM 初期化イメージの取得を重ねる

`apple_rootfs=y` または `auto` で公式イメージを起動するとき、新規ストアに公式 Kata カーネルを検証して設定したプロセスは、展開済みディスクの初回ダウンロード中に Apple の VM 初期化イメージも準備します。Apple CLI の有効設定にある `ghcr.io/apple/containerization/vminit:<数値版>` が未取得であることを確認し、同じストアに `container image pull --platform linux/arm64` で取得・展開します。ディスク取得後も初期化イメージを15秒待って完了しない場合や、先読みが失敗した場合は、通常の `container run` が取得を再試行します。[Apple CLI の pull](https://github.com/apple/container/blob/1.0.0/Sources/ContainerCommands/Image/ImagePull.swift)・[コンテナ起動時の取得順](https://github.com/apple/container/blob/1.0.0/Sources/Services/ContainerAPIService/Client/Utility.swift)

M1 Pro、macOS 26.5.2、Apple container 1.0.0 で、同じ公開 Workbench と空のホーム・ストアを使いました。両方式とも公式 Kata カーネルと展開済みディスクを取得し、`make test` からゲストの `cargo --version` と `rustfmt --version` の確認完了までを計測しています。

| 試行順 | 順次取得 | 同時取得 | 短縮 |
| --- | ---: | ---: | ---: |
| 同時 → 順次 | 35.991 秒 | 29.354 秒 | 6.637 秒 |
| 順次 → 同時 | 31.693 秒 | 27.885 秒 | 3.808 秒 |
| 中央値（各2回） | 33.842 秒 | 28.620 秒 | 15.4% |

同時取得で Apple CLI が VM 初期化イメージを取得・展開した時間は 11.780 秒、5.384 秒で、どちらもゲスト起動前に完了しました。4回とも初期化直後の Apple ストアには対象が存在せず、実行後に公式 vminit の内容、カーネルの SHA-256、専用サービスの終了とストアの削除を確認しました。測定対象は `hinoshiba/workbench:202648` の index `sha256:ba4f54d673882ee8e5c4b493f78ed1cf7708dca362dcbc29cd654815805230c4` です。公開回線での2組の測定であり、転送速度によって短縮幅は変わります。

再計測では、専用の空いている Mac ログインで対象のタグと index digest を固定し、2つの checkout を入れ替えて次のコマンドを実行します。上の測定では順次版 `ceb2a87`、同時版 `4af5293`、公開計測スクリプト `dd3ab1a` を使いました。

```sh
python3 tests/benchmark-cold-first-command.py --direct-product --samples 1 \
  --case prepared workbench "$IMAGE" --public prepared --prepared prepared \
  --public-index "$IMAGE" "$INDEX" --checkout "$CHECKOUT" --output "$RESULT"
```

## PR をマージする前の確認

最新の信頼できる既定ブランチのチェックアウトから `python3 scripts/checked_pr_head.py PR番号` を実行します。GitHub CLI の読み取り権限で、PR の変更ファイルから予定されたイメージ検証を求め、macOS・Ubuntu、バージョン定義、イメージ計画と各ビルド、該当時は修復試験を確認します。ホスト側や文書だけの変更で計画が空なら、GitHub の未展開のビルド行が `SKIPPED` になるのが正常です。GitHub の実行記録がこの PR・head SHA・対象ブランチに一意に結び付かない場合は SHA を出力しません。macOS の runner が割り当てられずキャンセルされた場合は、該当する runtime checks の実行 ID を見て `gh run rerun RUN_ID` で再実行し、成功を待ちます。[GitHub のジョブ再実行](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/re-run-workflows-and-jobs)

チェックが成功すると PR の head SHA だけが標準出力に出ます。すでにレビューした SHA を照合するには `--reviewed-head SHA` を追加してください。次の例はチェックに成功したときだけ、その SHA を条件にマージします。確認中や確認後に新しいコミットが届いた場合は、新しい差分をレビューして再度実行します。[GitHub CLI のマージ条件](https://cli.github.com/manual/gh_pr_merge)

```sh
pr=123
merge_sha=$(python3 scripts/checked_pr_head.py "$pr") &&
  gh pr merge "$pr" --repo github.com/hinoshiba/dockerfiles --merge --match-head-commit "$merge_sha"
```
