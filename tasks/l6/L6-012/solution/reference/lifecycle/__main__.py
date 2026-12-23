import argparse
import sys

from .core import (
    LifecycleError,
    read_json,
    run_migrate,
    run_plan,
    validate_roadmap_data,
    write_json_atomic,
)


def main(argv=None):
    parser = argparse.ArgumentParser(prog='lifecycle')
    sub = parser.add_subparsers(dest='command', required=True)

    p_plan = sub.add_parser('plan')
    p_plan.add_argument('--surface', required=True)
    p_plan.add_argument('--policy', required=True)
    p_plan.add_argument('--out', required=True)

    p_val = sub.add_parser('validate')
    p_val.add_argument('--roadmap', required=True)
    p_val.add_argument('--surface', required=True)
    p_val.add_argument('--policy', required=True)

    p_mig = sub.add_parser('migrate')
    p_mig.add_argument('--roadmap', required=True)
    p_mig.add_argument('--usage', required=True)
    p_mig.add_argument('--target', required=True)
    p_mig.add_argument('--state', required=True)
    p_mig.add_argument('--out', required=True)

    args = parser.parse_args(argv)

    if args.command == 'plan':
        try:
            surface = read_json(args.surface)
            policy = read_json(args.policy)
            roadmap = run_plan(surface, policy)
            write_json_atomic(args.out, roadmap)
        except LifecycleError as exc:
            print(str(exc))
            return 2
        return 0

    if args.command == 'validate':
        try:
            surface = read_json(args.surface)
            policy = read_json(args.policy)
            roadmap = read_json(args.roadmap)
            validate_roadmap_data(roadmap, surface, policy)
        except LifecycleError as exc:
            print(str(exc))
            if exc.code == 'INVALID_ROADMAP':
                return 1
            return 2
        print('VALID')
        return 0

    if args.command == 'migrate':
        try:
            roadmap = read_json(args.roadmap)
            usage = read_json(args.usage)
            out, state, changed = run_migrate(
                roadmap, usage, args.target, args.state
            )
            if changed:
                write_json_atomic(args.state, state)
            write_json_atomic(args.out, out)
        except LifecycleError as exc:
            print(str(exc))
            return 2
        return 0

    return 2


if __name__ == '__main__':
    sys.exit(main())
