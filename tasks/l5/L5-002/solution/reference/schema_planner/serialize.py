from .topo import topological_order, longest_chain_length

PHASES = ('expand', 'migrate', 'contract')


def assemble_output(database, tasks):
    order = topological_order(tasks)
    longest = longest_chain_length(tasks, order)
    task_ids = sorted(tasks)
    phase_lists = {}
    for phase in PHASES:
        phase_lists[phase] = [
            tid for tid in task_ids if tasks[tid]['phase'] == phase
        ]
    by_phase = {phase: len(phase_lists[phase]) for phase in PHASES}
    return {
        'database': database,
        'tasks': [tasks[tid] for tid in task_ids],
        'phases': phase_lists,
        'topological_order': order,
        'summary': {
            'task_count': len(tasks),
            'by_phase': by_phase,
            'longest_chain_length': longest
        }
    }
