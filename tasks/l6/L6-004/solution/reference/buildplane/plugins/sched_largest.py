class LargestTaskScheduler:
    def select_task(self, tasks):
        if not tasks:
            return None
        return sorted(
            list(tasks),
            key=lambda task: (-(len(task.payload or "") + len(task.command or "")), task.created_at, task.id),
        )[0]
