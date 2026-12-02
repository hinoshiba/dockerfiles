# Apple Silicon の軽量化と実機検証（2026年12月2日）

Apple M1 Pro（10コア、16 GiB）、macOS 26.5.2、Apple container 1.0.0 で計測しました。この回の開始時点はランチャー `ba9fc31`・公開イメージ `5f65dbf`、最終比較はランチャー `7f96549`・公開イメージ `123d2d8` です。公開イメージは Workbench と Claude/Codex それぞれで `latest` と `202648` の一致、Linux arm64 / amd64 の manifest とビルド来歴、arm64 に対応する両形式のディスクを確認しました。[最終版の digest と公開ジョブ](benchmarks/apple-optimization-2026-12-02/release.json)・[試験条件と追跡 Issue](https://github.com/hinoshiba/dockerfiles/issues/445)

## 今回の変更前後を同じ Mac で比較

各コールド試行は Apple のサービスを停止した状態から開始し、空の専用イメージストアと HOME を作りました。今回の 3 対は `make test` に実コマンドを渡し、配布方法は既定値のまま、サービス、カーネル、vminit、取得・展開、一般ユーザーの初期化を含めています。順番は旧・新、新・旧、旧・新とし、各列は 3 回の中央値です。インターネット帯域は制限していません。コールド計測では `ssh_agent=n ssh_files=n docker_socket=n` を指定し、実際のソケット転送とファイル共有は機能試験で確認しました。

| 操作 | 開始時（秒） | 最終版（秒） | 短縮率 | 各試行 |
| --- | ---: | ---: | ---: | --- |
| 空から Workbench の Cargo・rustfmt | 69.469 | 19.421 | 72.04% | [通常の既定値での全 6 回](benchmarks/apple-optimization-2026-12-02/cold-workbench.json) |
| 空から最新版の Codex → Claude、両コマンド終了 | 40.387 | 40.020 | 0.91% | [両 CLI の全 6 回](benchmarks/apple-optimization-2026-12-02/cold-codex.json) |
| 同じ起動で全 4 プラグインの操作完了 | 40.929 | 40.534 | 0.96% | [各プラグインの版、ハッシュ、実行時刻](benchmarks/apple-optimization-2026-12-02/cold-codex.json) |

Workbench の旧版は OCI、新版は準備済み XZ を自動選択し、どちらも Cargo 1.100.0、rustfmt 1.11.0 を確認しました。AI の開始時点はすでに準備済みディスクを使用していました。両 CLI では Codex 0.173.0 と Claude Code 2.1.334 を実行し、`cc@sendbird`、`codex@openai-codex`、`security-guidance@claude-plugins-official`、`ecc@dockerfiles-ecc` の各機能をオフラインで検査しました。課金対象のモデル呼び出しは行っていません。

AI の全機能までの 3 対は 43.064 → 48.935、40.929 → 40.534、40.763 → 40.378 秒で、今回の開始時点に対するコールド 50% 短縮には届きませんでした。新旧とも中央値に当たる第 2 対の新版では、開始から検証済みディスクの完成まで 22.546 秒かかっています。両コマンドまでのゲスト受信量は中央値 13.02 → 40.36 MB で、差の原因は特定できていません。準備済みディスクの取得要求から検証完了までを仮にゼロとしても、他の段階を固定すると両 CLI まで 20.98 秒残り、開始時の半分に相当する 20.19 秒を上回ります。取得とゲスト初期化の両方を対象とする次の実験を追跡しています。[残るコールド短縮の課題](https://github.com/hinoshiba/dockerfiles/issues/487) [重複を除いた時間内訳](https://github.com/hinoshiba/dockerfiles/issues/445#issuecomment-7343697737)・[端末・ディスク・プラグインの時刻記録](benchmarks/apple-optimization-2026-12-02/cold-codex.json)

同じ最終公開版で通常のフォアグラウンド起動 `make target=claude` も 1 回計測しました。Claude は 40.597 秒、続く Codex の完了は 40.626 秒、全プラグインの操作完了は 41.174 秒でした。[通常起動の各時刻](benchmarks/apple-optimization-2026-12-02/cold-claude-foreground.json)

## 最適化前の通常 OCI からの通算比較

最適化前のランチャー `d758670` と通常 OCI の公開 index `ccc7dc9e…` でも、同じ Mac で新たに計測しました。新旧それぞれで実際のフォアグラウンド `make target=codex` または `make target=claude` を起動し、配布方法は既定値、イメージとユーザーキャッシュは毎回空です。各順序で 3 対を交互に実行し、共通の最新版、全 4 プラグインの manifest と Claude 側 3 件の git commit、両コマンドの終了、各プラグインの操作結果を照合しました。

| 最初に起動するコマンド | 両 CLI 完了（秒） | 短縮率 | 全プラグイン操作完了（秒） | 短縮率 | 各試行 |
| --- | ---: | ---: | ---: | ---: | --- |
| `make target=codex` | 105.523 → 39.339 | 62.72% | 106.120 → 39.886 | 62.41% | [全 6 回](benchmarks/apple-optimization-2026-12-02/historical-codex.json) |
| `make target=claude` | 99.283 → 40.257 | 59.45% | 99.834 → 40.812 | 59.12% | [全 6 回](benchmarks/apple-optimization-2026-12-02/historical-claude.json) |

Claude 比較の最初の試行は、時間計測前の公開メタデータ取得で Docker Hub が HTTP 429 を返して終了しました。匿名枠が回復してから同じハーネスと配布経路で全 6 回を実行しました。後続のハーネスでは、明示的な digest の検証用メタデータを計測外で再利用するオプションを追加しています。ローカル HTTP で 2 回の事前検査・同一 pin 確認の GET が 18 → 3 件になり、改ざんしたバイトは拒否しました。[計測開始前の記録](benchmarks/apple-optimization-2026-12-02/registry-preflight.json)・[取得と検証の回帰試験](https://github.com/hinoshiba/dockerfiles/pull/486)・[Docker Hub の制限](https://docs.docker.com/docker-hub/usage/pulls/)

### 同じ条件で再計測する

リポジトリのルートから、Apple container サービスを使用中でない Apple Silicon のテスト用ログインで実行します。各試行の HOME とストアはランナーが個別に作成・回収します。新たな計測では、その時点の CLI の最新版を照会します。

```sh
(
  set -eu
  measure_dir=$(mktemp -d)
  echo "$measure_dir"
  cleanup() {
    for side in old new; do
      if [ -f "$measure_dir/$side/.git" ]; then
        git worktree remove "$measure_dir/$side"
      fi
    done
  }
  trap cleanup EXIT
  git worktree add --detach "$measure_dir/old" d758670
  git worktree add --detach "$measure_dir/new" 7f96549
  old_ai=hinoshiba/claude-codex:202648@sha256:ccc7dc9ef0830f9f7f44ff6ba6c35329ff98cf7e48d3cdc021edf6951bfc30ba
  new_ai=hinoshiba/claude-codex:202648@sha256:0420c25c7471f098a58ad5e33065c1de48f68f5dabab6d605c24afa6740d5263
  for target in codex claude; do
    python3 -B "$measure_dir/new/tests/benchmark-cold-first-command.py" \
      --direct-product --trace-stages --samples 3 --mode latest --skills full \
      --verify-both --exercise-plugins --checkout "$measure_dir/new" \
      --case-checkout old-default "$measure_dir/old" \
      --case old-default "$target" "$old_ai" --public old-default \
      --default-delivery old-default --foreground old-default \
      --case new-default "$target" "$new_ai" --public new-default \
      --prepared new-default --expect-xz new-default --default-delivery new-default \
      --foreground new-default --output "$measure_dir/$target.json"
    python3 -B tests/compare-cold-ai.py --minimum-percent 50 "$measure_dir/$target.json"
  done
)
```

保存済みの結果は VM を起動せずに検算できます。

```sh
for target in codex claude; do
  python3 -B tests/compare-cold-ai.py --minimum-percent 50 \
    "docs/benchmarks/apple-optimization-2026-12-02/historical-$target.json"
done
```

## イメージとホームを再利用した場合

公開 AI の同じ digest と初期化済みのテスト用 HOME を共有し、毎回別の VM を作って旧・新ランチャーを交互に起動しました。両 CLI の完了は **21.470 → 15.540 秒（27.62%）**、全 4 プラグインの操作完了は **22.107 → 16.181 秒（26.81%）**、両 CLI までのゲスト受信量は **374,231,021 → 724,926 B（99.81%）** でした。新ランチャーの直前が旧版だった 2 回はトークン取得を含む公開イメージ確認の HTTP 要求が 6 件、新版が続いた 1 回は 0 件でした。いずれも最新版の npm アーカイブ 4 個を再利用しています。[初期化と全 6 回の記録](benchmarks/apple-optimization-2026-12-02/warm-ai.json)

Workbench は新旧それぞれの専用 HOME に各公開版を準備し、同じ digest を繰り返し指定して毎回別の VM を作りました。Cargo と rustfmt の中央値は旧 OCI **1.289 秒**、新しい準備済みディスク **2.364 秒**で、1.075 秒（83.41%）長くなりました。3 対とも旧 OCI が速く、ホストのランチャーによるレジストリ HTTP 要求は両方 0 件でした。新しい VM ごとに専用書き込みボリュームを作る時間を含みます。Apple container 1.0.0 のボリューム作成は初期化を伴います。ボリューム作成呼び出しからクローン配置までの時間は 0.791〜0.816 秒で、初期化だけに費やした時間は分かりません。512 GiB の容量とゲストごとの書き込み分離を維持しました。[Apple 実装と検討結果](https://github.com/hinoshiba/dockerfiles/issues/445#issuecomment-7343910473) 既存の名前付き Workbench への再接続は別に計測しています。[各起動と初期準備の時刻](benchmarks/apple-optimization-2026-12-02/warm-workbench.json)・[比較コマンド](apple-warm-delivery.md)

現行のランチャーだけを使う補足試験では、同じ初期化済み HOME で可変タグ `202648` を 3 回指定しました。各回でトークン取得 1 件と manifest 照会 1 件があり、同じ公開 digest と両 CLI の最新版を確認しました。両コマンドの中央値は 10.923 秒、全 4 プラグインの操作完了は 11.515 秒、ゲスト受信量は 727,845 B でした。[公開タグの全 3 回](benchmarks/steady-public-mutable-ai.json)・[試験と再現コマンド](https://github.com/hinoshiba/dockerfiles/pull/483)

この比較の後、ローカルに取り込み済みの公式 Workbench を不変の index で指定する通常の `make target=workbench` も改善しました。フルの digest、Linux arm64 の manifest と設定を Apple のローカルストアで確認できた場合に再 pull を省きます。公開版での 3 対は **3.169 → 1.440 秒（54.57% 短縮）**、ネイティブの pull 呼び出しは毎回 1 → 0、全回で非 root の Cargo と rustfmt が動きました。可変タグ、別のプラットフォーム、明示 pull は従来の取得を行います。これは `e211fab` に入った追加の変更で、空の環境・準備済みディスクの比較は上記の `7f96549` での値です。[各試行と対象条件](benchmarks/apple-first-command/public-workbench-installed-pin.json)・[実装と確認手順](https://github.com/hinoshiba/dockerfiles/pull/488)

## 個別に測った効果と負担

| 変更 | 実測と条件 |
| --- | --- |
| Workbench の公開ディスク | 最終版は BGZF 884,721,795 B、XZ 541,637,452 B。空の環境には小さい形式を選び、BGZF に対応する旧クライアントには同じ内容の BGZF を配布する。最終公開ジョブの準備・検証・公開は Workbench 356.5 秒、AI 383.2 秒。[公開記録](benchmarks/apple-optimization-2026-12-02/release.json) |
| XZ 展開のメモリ | 先行公開版の取得・展開時の最大 RSS は Workbench 375.6 → 317.9 MiB、AI 407.5 → 303.9 MiB。所要時間はそれぞれ 0.30 秒と 0.10 秒増えた。公開バイト、全 extent の位置と内容は新旧で一致した。[8 回の実測](benchmarks/apple-first-command/macos-xz-restore.json) |
| 起動後の EXT4 書き込み | 同一の準備済みユーザーキャッシュを持つ実 AI ゲストで、コマンド開始から 120 秒の仮想ブロック端末への書き込みが 8,557,682,688 → 167,936 B。APFS クローン割当の最大増加は逆に 180,224 → 311,296 B。物理 SSD の書込量は未計測。[ゲストとホストの各時点の値](https://github.com/hinoshiba/dockerfiles/issues/448) |
| 取得中の別ゲストへの影響 | 同じ HOME で新しい AI ディスクを取得しているとき、準備済み Workbench の Cargo と rustfmt が 15.659 → 2.576 秒（83.55% 短縮、3 対）。単独の補足は 2.437 → 2.433 秒。マージ後のランナーで同じ公開版を再試験した追加の 1 対では 14.229 → 2.440 秒、同時取得側では、各回とも同梱版の Codex コマンドが完了した。明示的な掃除は実行中の取得を引き続き待つ。[各回の時刻](benchmarks/public-apple-concurrent-workbench.json)・[追加の再試験](benchmarks/apple-optimization-2026-12-02/concurrent-replay.json) |
| AI の再起動時の npm 取得 | 先行公開版で同じ版の 4 アーカイブ（349,720,584 B）を利用者専用キャッシュに保持。ゲストの両コマンドまでの受信量は 374.18 → 0.73 MB。別採取したホスト処理は最新版のメタデータ 4 件・本文 12,949 B、アーカイブ要求 0 回。`apple_ai_cache=n` で無効化できる。[HTTP と実ゲストの記録](benchmarks/apple-first-command/public-ai-warm-package-cache.json) |
| 名前付き Workbench の再接続 | 対象だけを調べるようにし、Apple CLI 呼び出しが 7 → 4 回。`make attach` の中央値は 0.253 → 0.219 秒、`make all` は 0.268 → 0.226 秒（各 10 対）。[再接続の実測](benchmarks/public-workbench-warm-reattach.json) |
| PR のビルド費用 | Workbench・AI の両方を検証する runner 時間合計は 16 分 48 秒 → 7 分 1.5 秒（58.18% 減）。8 イメージ全体では 23 分 54 秒 → 13 分 19 秒（44.28% 減）。別のホスト専用 PR では不要な 841 runner 秒を観測し、検証したマージ結果の正しい親との差分を使うようにした。[共有ビルドの実測](https://github.com/hinoshiba/dockerfiles/pull/456)・[変更対象の判定](https://github.com/hinoshiba/dockerfiles/pull/470) |

各行は別々の比較です。時間、転送サイズ、ゲスト受信量、仮想ディスク書き込み、runner 時間は個別の指標で、請求額・総 TLS 通信量・モデルのトークン料金は測定していません。CPython の同一 bytecode の重複排除で圧縮済み Python レイヤーは 6.29 MB 小さくなりました。ARM64 BCJ は XZ の配布を 3.91% 小さくできましたが、旧デコーダーを保つと追加で 565.77 MB を保存するため採用を見送りました。ECC プラグインの登録順序変更も、実機で短縮を再現できず現行順序を保ちました。[CPython のレイヤー計測](https://github.com/hinoshiba/dockerfiles/issues/431)・[BCJ の比較](https://github.com/hinoshiba/dockerfiles/issues/440)・[ECC の比較](https://github.com/hinoshiba/dockerfiles/issues/432)

## 公開直後の動作と復旧

最終版の通常 OCI タグの昇格完了から Apple ディスク付きの両タグがそろうまで、Workbench は 6 分 42 秒、AI は 13 分 05 秒かかりました。先行公開時はそれぞれ 7 分 00 秒、14 分 06 秒です。空の Mac でこの間に起動すると、`apple_rootfs=auto` は通常 OCI を使い、`apple_rootfs=y` は準備済みディスクが必要なため失敗します。直前の完成済み index を digest で固定すると、そのディスクが利用できます。BGZF と XZ を併存させるため、レジストリでは XZ の分だけ Workbench 541,637,452 B、AI 588,859,944 B の追加オブジェクトを保持します。[公開スケジュールと修復手順](apple-rootfs-publication.md#公開済みイメージのディスク配布を再開する)

Apple ディスクのジョブだけが失敗した場合は、元の Actions 実行で `gh run rerun <run-id> --failed` を実行できます。手動の修復では元の週と通常 OCI の digest を使用します。使い捨ての OCI レジストリで、一方のタグのみ更新された状態からの修復、繰り返し実行、選択した週タグが別のリリースに移った場合の拒否、および両 CPU 向け manifest・来歴・両形式のディスクの保持を確認しました。[復旧テストの実行](https://github.com/hinoshiba/dockerfiles/actions/runs/46868707989/job/143416844389)

旧ランチャー `4171164` も空のストアと HOME から最終 Workbench を起動できました。公開 index から BGZF（884,721,795 B）を選び、実際の取得・展開から Cargo と rustfmt まで 51.346 秒、専用サービスの終了とストア削除も確認しました（1 回）。[旧読み取り側の実機結果](benchmarks/apple-optimization-2026-12-02/legacy-bgzf.json)

## 操作・セキュリティの回帰

公開 arm64 の Workbench と AI を同じ Mac でそれぞれネットワーク無効・ホストマウントなしで起動し、Rust 1.100.0、Go 1.27.4（cgo を含む）、C++、C からの CPython 3.12.16 の組み込みを実際にコンパイルして実行しました。両イメージで Node 26.13.1 と Python 拡張、圧縮と SQLite も検査しました。Workbench では日常コマンドと 4 言語のプロジェクト生成・`make help` を追加で確認し、各ゲストは終了時に削除しました。[読み取った版、試験スクリプトの SHA-256、実行結果](benchmarks/apple-optimization-2026-12-02/public-toolchains.json)

- 公式の CPython ソースは展開前にチェックアウト内の版別 SHA-256 と照合します。更新用ジョブは PSF 公式メタデータから版と対応するハッシュを同じ PR に入れます。3.12.16 では実際の配布署名の検証と、アーカイブの 1 バイト変更を拒否する確認も行いました。[ソース検証](https://github.com/hinoshiba/dockerfiles/pull/466)
- Apple ブローカーで子コンテナの大量の標準出力と標準エラーが重なったとき、Mac 標準 Python 3.9 で完了前に接続が切れる不具合を修正しました。公開 Workbench で両チャネルのバイト列・バイナリ入力・終了コード 17・切断後の回収を確認しています。[修正と回帰試験](https://github.com/hinoshiba/dockerfiles/pull/473)
- 使い捨て SSH Agent からの署名、読み取り専用・書き込み可能なマウント、Docker socket の無効化、ネストした Apple / Docker 実行、Compose・Dev Container、Claude / Codex のローカル MCP を実機で検査しました。個人の 1Password の鍵・承認画面は対話手順で確認できます。[Mac の受け入れテスト](apple-acceptance.md)
- プライベートキャッシュに別タグの壊れた記録があっても、必要な Workbench は起動できます。自動掃除は不明な所有者のテンプレートを残し、明示した全イメージの掃除では破損した記録も回収できます。[実機での回復確認](https://github.com/hinoshiba/dockerfiles/issues/459)
- 通常の `make target=workbench` は互換性を確認できる子コマンドを Apple に振り分けます。`make target=workbench docker_backend=docker` で Docker に固定でき、既存シェルでは `WORKBENCH_DOCKER_BACKEND=docker` を指定できます。[コマンド別の振り分け条件](container-runtimes.md#通常の-workbench-で-docker-コマンドの実行先を選ぶ)
- 最終統合後の Mac で `make check` は 453 件中 450 件成功、3 件スキップ、失敗 0 件でした。スキップされた実際の npm・APT を使う 3 ケースも、ネットワーク無効の非 root Linux ゲストで個別に実行しました。npm のバージョン変化に伴うキャッシュ更新、オフライン時のインストールからアンインストール、署名済み APT ミラーへの切り替えと全候補破損時の拒否がすべて成功しました。[実行した各テストと結果](benchmarks/apple-optimization-2026-12-02/test-summary.json)
- 実ゲストから取得した Screen・Vim の描画を、配布元の署名を検証した iTerm2 3.7.9 で再生しました。想定と異なる開発チームの指定、および別の Apple 署名済みアプリを与える試験では、バイナリの実行前に拒否されました。[配布元の確認と実物を使った検査](https://github.com/hinoshiba/dockerfiles/pull/476) CJK を含むツリーの表示直後と再描画後を比べると、先行公開版で 40 列・91 列、分割レイアウトとも Metal、従来レンダラーのそれぞれで、初期表示と再描画の差は 0 ピクセルでした。元の問題がある Vim 設定に戻した対照試験では 87,770〜191,353 ピクセルの差を検出しました。[対照試験の全件](benchmarks/apple-optimization-2026-12-02/iterm-negative-control.json)・[実行可能な iTerm2 テスト](https://github.com/hinoshiba/dockerfiles/pull/472)

最終公開版でも通常 OCI と準備済みディスクの双方で、各 36 パターン・758 行の Screen と Vim の描画を検証しました。実際の iTerm2 では、2 サイズの CJK ツリーと 3 ペインを使った 6 比較すべてで差は 0 ピクセルでした。初回の通常 OCI の Screen 起動試験では、デフォルトプロファイルの準備判定が 90 秒でタイムアウトしました。初回の記録では原因を特定できず、この試行を失敗として保存しました。[最終版の機能試験と描画ハッシュ](benchmarks/apple-optimization-2026-12-02/compatibility.json)

同じ最終 arm64 の OCI manifest・設定・レイヤーを実機の Docker Desktop にローカルで読み込み、標準とカスタムの Screen プロファイルを各 1 回新規起動・1 回再起動しました。4 起動すべてで、指定したウィンドウと再アタッチ、終了後のコンテナの生存を確認し、テスト用タグを削除しました。[Docker 側の識別子と結果](benchmarks/apple-optimization-2026-12-02/docker-screen.json)

### Screen の初期表示を待つ試験の修正

従来の名前付き Workbench は対話コマンドをバックグラウンドの主プロセスと attach の両方で実行し、早く detach するコマンドではコンテナが終了し得ました。先行修正で通常シェルを主プロセスに保ち、Screen を接続済み端末で 1 回だけ実行するよう変更しています。[起動ライフサイクルと Vim 描画の修正](https://github.com/hinoshiba/dockerfiles/pull/384)

保持済みコンテナの再起動でタイムアウトを再現した際、起動コマンドは 1 回だけ実行され、コンテナ、Vim のプロセス、標準の 3 ウィンドウは生きていました。GNU Screen 4.9.1 の `screen -Q windows` はウィンドウ一覧を接続中の端末にも表示し、選択されたウィンドウの出力読み取りを一時停止します。旧試験は Vim のログを待つ間に一覧を繰り返し照会し、この停止を延長していました。[GNU Screen 上流コードと実機の照合](https://github.com/hinoshiba/dockerfiles/issues/481#issuecomment-7345426435)

最終公開版での 3 対の制御試験では、連続照会中は Vim ペインの非空行が 2 行、新しいログは 0 B にとどまりました。照会を止めるだけで、キー入力やリサイズを加えず 7 秒後に 22 行と 2,596〜2,611 B のログが現れました。初期表示を受動的に待った 3 回はすべて最初から正常でした。修正した試験は、その起動で Vim が出力したタイトルを先に受け取り、続いてウィンドウ構成を調べます。利用者の iTerm で以前コンテナ自体が終了した事象については、同じ原因かを確認できていません。[照会の有無で比較した 3 対](benchmarks/public-screen-startup-query.json)・[iTerm2 による初期表示の比較](benchmarks/public-screen-query-iterm.json)・[修正](https://github.com/hinoshiba/dockerfiles/pull/489)

修正後は標準とカスタムのプロファイルを各 16 組、新規起動と保持済みコンテナの再起動で **64/64 起動**確認しました。標準の 32 起動すべてで、Vim が出力した実タイトルと空白でない初期ペインの両方を確認しました。うち 4 起動で公開 pin を直接指定し、残る 60 起動は同じ公開 index のローカル別名を使用しました。また `da2db4e`（取得済み pin の再 pull 省略を含む）でも公開 pin を直接指定し、別に 4/4 起動が成功しました。従来の照会を行う方式での独立した 64 起動は 63 成功・1 失敗でした。[各起動結果とテスト対象の識別子](benchmarks/public-screen-passive-boots.json)

同じ名前付き Workbench 上の Screen シェルを **55 分 50.691 秒**保ちました。初回と再接続 14 回の計 15 回で、同じシェル PID とメモリ上の変数が残り、Mac 側のリサイズがゲストの実端末寸法に反映されました。最後にシェルの終了処理、名前付きゲストの削除、専用ストアのゲスト・ボリューム各 0 件、Apple サービスの登録解除を確認しました。[各再接続・端末寸法・最終終了結果](benchmarks/apple-optimization-2026-12-02/long-screen.json)
