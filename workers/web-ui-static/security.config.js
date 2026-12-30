// 配信ヘッダーの唯一の設定。ビルド時に _headers と Worker 用の定義を生成する。
export default {
  // "enforce" または "report-only"。ビルド時に環境変数 WEB_CSP_MODE で上書きできる。
  cspMode: "enforce",
  r2Origin: "https://9bc0de3743f8ddac0056746233b77513.r2.cloudflarestorage.com",
};
