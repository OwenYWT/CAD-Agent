import SelectionGrant from "../agent/SelectionGrant";
import { useEffect, useState } from "react";
import { confirmDurableTask, getDurableTaskSnapshot } from "../../services/clients/tasks";
import type { DurableTaskSnapshot } from "../../types";
import DesignAnswer from "../agent/DesignAnswer";

const STATUS: Record<string,string> = {
  pending:"等待执行", planning:"正在制定执行计划", running:"正在执行", cancelling:"正在取消任务",
  waiting_confirmation:"执行计划等待确认", failed:"任务执行失败", cancelled:"任务已取消", timed_out:"任务执行超时",
};
const REVIEWS: Record<string,string> = {
  committed:"版本已提交", rejected:"变更已拒绝", rolled_back:"版本已回退", changes_requested:"已要求修改",
  pending_review:"候选模型已生成，待审阅", accepted:"候选已接受，等待保存",
};

function taskTitle(task: DurableTaskSnapshot) {
  if (task.status === "succeeded") {
    const review = task.change_set;
    return review?.id && REVIEWS[review.status] || "任务已结束，尚未确认模型结果";
  }
  if (task.status === "waiting_confirmation" && task.confirmation?.question_id) return "等待回答设计问题";
  return STATUS[task.status] || "任务状态尚未同步";
}

interface Props {
  taskId: string;
  documentId: string;
  headVersion: number;
  canCommit: boolean;
  projectId: string;
  onReview: (id: string) => void;
}

export default function DocumentTaskPanel({taskId,documentId,projectId,headVersion,canCommit,onReview}: Props) {
  const [task,setTask] = useState<DurableTaskSnapshot | null>(null);
  const [error,setError] = useState("");
  const [reload,setReload] = useState(0);
  const [pending,setPending] = useState(false);
  const [reply,setReply] = useState<{id:string; delivered:boolean} | null>(null);
  const confirmation = task?.status === "waiting_confirmation" ? task.confirmation : null;
  const question = confirmation?.question_id || confirmation?.plan_hash;
  const answer = reply && reply.id === question ? reply : null;
  const disabled = pending || !!error || !!answer?.delivered;

  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      try {
        const signal = AbortSignal.any([controller.signal,AbortSignal.timeout(15000)]);
        const snapshot = await getDurableTaskSnapshot(taskId,signal);
        if (controller.signal.aborted) return;
        const branch = snapshot?.request_payload?.branch_id;
        if (snapshot?.id !== taskId || snapshot.project_id !== projectId || branch !== documentId ||
            !Number.isSafeInteger(snapshot.last_event_sequence) ||
            (snapshot.confirmation && snapshot.confirmation.workflow_run_id !== taskId)) {
          setTask(null);
          setError("任务与当前文档不匹配");
          return;
        }
        setTask(old => old && old.last_event_sequence > snapshot.last_event_sequence ? old : snapshot);
        setError("");
        if (["failed","cancelled","timed_out"].includes(snapshot.status)) return;
        if (snapshot.status === "succeeded" && snapshot.change_set &&
            ["committed","rejected","rolled_back","changes_requested"].includes(snapshot.change_set.status)) return;
        timer = setTimeout(() => void poll(),2000);
      } catch {
        if (!controller.signal.aborted) {
          setError("任务状态尚未同步");
          timer = setTimeout(() => void poll(),5000);
        }
      }
    };
    void poll();
    return () => { controller.abort(); clearTimeout(timer); };
  },[taskId,documentId,projectId,headVersion,reload]);

  const confirm = async (accepted: boolean, text?: string) => {
    if (!question || disabled) return;
    setPending(true);
    try {
      await confirmDurableTask(taskId,accepted,text ?? (accepted ? "确认共享文档修改计划" : "拒绝共享文档修改计划"),
        confirmation?.question_id,confirmation?.plan_hash);
      setReply({id:question,delivered:true});
    } catch {
      setReply({id:question,delivered:false});
      setError("任务状态尚未同步");
    } finally {
      setPending(false);
      setReload(n=>n+1);
    }
  };

  return <section className="ww-inspector-section ww-shared-task" aria-label="文档任务">
    <h3 aria-live="polite">{error || (task ? taskTitle(task) : "正在读取任务…")}</h3>
    {typeof task?.request_payload?.objective === "string" && <p className="type-caption break-words" data-i18n-skip>{task.request_payload.objective}</p>}
    {error && <button className="workspace-button" type="button" onClick={()=>setReload(n=>n+1)}>刷新任务状态</button>}
    {answer && <p role="status">{answer.delivered ? "已发送确认，等待任务更新" : "未收到确认回执，请核对最新任务状态"}</p>}
    {confirmation?.question_id ? <DesignAnswer key={confirmation.question_id} question={confirmation.reason}
      references={confirmation.part_references} disabled={disabled} onAnswer={text=>void confirm(true,text)}/>
      : confirmation?.plan_hash ? <div className="mt-2 type-caption"><p>{confirmation.reason}</p>
      <p>{confirmation.affected_objects?.map(o => o.label).join("、")}</p>
      <SelectionGrant selection={confirmation.selection_context} />
      <div className="mt-2 flex flex-wrap gap-2"><button className="workspace-button" type="button" disabled={disabled} onClick={() => void confirm(false)}>拒绝</button>
        <button className="workspace-button" type="button" disabled={disabled} onClick={() => void confirm(true)}>确认并继续</button></div></div> : null}
    {task?.error_message && task.status !== "cancelled" && <details><summary>错误码与调用详情</summary><p>{task.error_message}</p></details>}
    {task?.status === "succeeded" && task.change_set?.id && <button className="workspace-button mt-2" type="button" disabled={!!error} onClick={() => onReview(task.change_set!.id)}>{task.change_set.status === "accepted" && canCommit ? "继续保存" : "审阅任务变更"}</button>}
  </section>;
}
