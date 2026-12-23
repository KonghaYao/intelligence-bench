class LIFOScheduler:
    def select_task(self, tasks):
        if not tasks:
            return None
        return tasks[-1]
