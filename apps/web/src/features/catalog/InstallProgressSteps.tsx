import { useTranslation } from 'react-i18next'
import { Progress } from '@/components/ui/progress'
import { RunSteps, type RunStepItem } from '@/components/ui/run-steps'
import { installStepCount, type InstallProgress } from '@/lib/catalog/install-progress'

interface InstallProgressStepsProps {
  progress: InstallProgress
}

/** A workspace install as it goes: the overall bar, then one line per repo. */
export function InstallProgressSteps({ progress }: InstallProgressStepsProps) {
  const { t } = useTranslation()
  const { done, total } = installStepCount(progress)

  const steps: RunStepItem[] = [
    {
      id: 'download',
      label: t('catalog.install_step_download'),
      status: progress.entry === 'download' ? 'active' : 'done',
      startedAt: progress.entryStartedAt,
    },
    {
      id: 'write',
      label: t('catalog.install_step_write'),
      status: progress.entry === 'download' ? 'pending' : progress.entry === 'write' ? 'active' : 'done',
      startedAt: progress.entryStartedAt,
    },
    ...progress.children.map((child, i): RunStepItem => ({
      id: `child-${i}`,
      label: `${t(`catalog.type_${child.type.replace(/-/g, '_')}`)} · ${child.name}`,
      status: child.status === 'download' || child.status === 'write' ? 'active' : child.status,
      startedAt: child.startedAt,
      detail: child.status === 'download' || child.status === 'write' ? t(`catalog.install_phase_${child.status}`) : undefined,
    })),
  ]

  return (
    <div className="flex flex-col gap-3">
      <div className="flex items-center gap-3">
        <Progress value={(done / total) * 100} className="flex-1" />
        {/* Before the tree is read the total is not known yet. */}
        {progress.children.length > 0 && (
          <span className="text-xs tabular-nums text-muted-foreground">{`${done} / ${total}`}</span>
        )}
      </div>
      <RunSteps steps={steps} />
    </div>
  )
}
