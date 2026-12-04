const phases = {
  received: "受付が完了しました",
  starting: "処理の開始を依頼しています",
  accepted: "開始依頼が届きました。処理の開始を待っています",
  running: "処理中",
  uncertain: "開始依頼が届いたか確認できません",
  failed: "処理を開始できませんでした",
};

export function validDispatch(value) {
  return value == null || (Object.hasOwn(phases, value.state) && typeof value.reason === "string"
    && typeof value.canResume === "boolean" && typeof value.token === "string" && value.token.length > 0);
}

export function dispatchDisplay(value) {
  if (!value) return {state:"unrecorded", title:"開始状況の記録がありません", refresh:true};
  const {state, reason, canResume} = value;
  const resume = canResume ? "この受付から再開" : "";
  let title = phases[state];
  if (value.reasonCode === "worker_stopped" && state === "failed") title = "処理が途中で止まりました";
  else if (canResume && (state === "accepted" || state === "starting" || state === "running")) title = "処理の進み具合を確認できません";
  return {state, title, reason, resume,
    refresh: !resume && (state === "uncertain" || state === "failed"),
    waiting: state === "starting" || state === "accepted"};
}
