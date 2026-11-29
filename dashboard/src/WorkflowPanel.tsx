import { CircleAlert, ExternalLink, ListChecks } from 'lucide-react';
import type { SessionDetail, WorkflowTask } from './sessions';
import { localize, workflowKinds } from './journal';

function priorityLabel(value: string) {
  return value === 'high' ? 'Высокий' : value === 'medium' ? 'Средний' : 'Низкий';
}

function Task({ task, onJump }: { task: WorkflowTask; onJump: (offset?: number) => void }) {
  return (
    <li className="workflow-task" data-priority={task.priority}>
      <div className="workflow-task-head">
        <strong>{task.title}</strong>
        <span className="workflow-priority">{priorityLabel(task.priority)}</span>
      </div>
      <p>{task.detail}</p>
      {task.kind !== 'quality_review' && <div className="workflow-task-foot">
        <span>{workflowKinds[task.kind] ?? task.kind} · {localize(task.status)}</span>
        {task.source_event?.offset_ms != null && onJump && (
          <button type="button" onClick={() => onJump(task.source_event?.offset_ms)}>
            <ExternalLink size={13} /> Перейти к событию
          </button>
        )}
        <span className="workflow-action">{task.action}</span>
      </div>}
    </li>
  );
}

export function WorkflowPanel({ session, onJump }: { session: SessionDetail; onJump?: (offset: number) => void }) {
  const workflow = session.workflow;
  if (!workflow?.tasks.length) return null;
  return (
    <section className="workflow-panel" aria-labelledby="workflow-heading">
      <div className="workflow-heading">
        <ListChecks size={19} />
        <h3 id="workflow-heading">Следующие действия</h3>
        <span className="workflow-count">{workflow.open}</span>
        {workflow.priority === 'high' && <CircleAlert size={16} className="workflow-alert" aria-label="Есть задачи высокого приоритета" />}
      </div>
      <ul className="workflow-list">
        {workflow.tasks.map((task) => <Task key={task.id} task={task} onJump={(offset) => offset != null && onJump?.(offset)} />)}
      </ul>
    </section>
  );
}
