"""
Example 6 - Task logic: Observations -> TaskOutput (events, control, vars).

Module:  DistanceTask, a TaskLogic subclass written here: the paradigm's rule.
Input:   every Observation, in order (async lossless: on its own thread,
         never skipping one, whatever the GUI is doing).
Output:  a TaskOutput per observation:
           events   'Goalin' once, when the distance travelled reaches the goal
           vars     distance, goal, trial (saved per observation, plotted)
           control  (unused here; example 8 shows control values)
         Commands (task.command('reset', trial=...), 'set_goal') are applied
         between observations and logged with the frame they took effect.

The task never looks at the wall clock or the GUI, so the same observations
always give the same outputs.  That makes it testable without video:

  --offline   Runs the task with run_task() on a list of synthetic
              Observations (no video, no Qt, no thread): Observations in,
              TaskOutputs out.  Also checks that splitting the input into
              batches gives the same outputs.

  (default)   Live: the distance grows as the animal moves; 'Goalin' is
              emitted once.  [r] starts a new trial (reset command); [+]/[-]
              change the goal.  The status shows the task's lag behind the
              camera (capture time of the newest processed observation).

Try:
    python ex06_task_logic.py --offline
    python ex06_task_logic.py --source synthetic
    python ex06_task_logic.py --source mouse --goal 1500
"""

import math

import common
from phonotaxis.pipeline import Event, Observation, TaskOutput
from phonotaxis.task import TaskLogic, run_task
from phonotaxis.timing import now_ns


class DistanceTask(TaskLogic):
    """Distance travelled in the trial; 'Goalin' once it reaches ``goal`` px."""

    name = 'distance'

    def __init__(self, goal: float = 2000.0):
        super().__init__()
        self.goal = float(goal)
        self.trial = 0
        self.on_reset()

    def declare_events(self):
        return ['Goalin']

    # commands: task.command('reset', trial=3), task.command('set_goal', goal=1500)
    def on_reset(self, trial=None):
        self.distance = 0.0
        self.prev = None
        self.reached = False
        if trial is not None:
            self.trial = trial

    def on_set_goal(self, goal):
        self.goal = float(goal)

    def step(self, obs: Observation) -> TaskOutput:
        events = []
        if obs.valid:
            if self.prev is not None:
                self.distance += math.hypot(obs.x - self.prev[0], obs.y - self.prev[1])
            self.prev = (obs.x, obs.y)
        else:
            self.prev = None                     # no distance across untracked frames
        if not self.reached and self.distance >= self.goal:
            self.reached = True                  # the latch: once per trial
            events.append(Event('Goalin', obs.frame_id, obs.t_capture_ns, self.name))
        return TaskOutput(obs.frame_id, obs.t_capture_ns, events,
                          vars={'distance': self.distance, 'goal': self.goal, 'trial': self.trial})


# ---------------------------------------------------------------------------
# Offline: the module alone
# ---------------------------------------------------------------------------

def synthetic_observations(n=600, speed=400.0, fps=200.0):
    """A straight walk at constant speed, with frames 100-109 untracked."""
    out = []
    for i in range(n):
        t_ns = int(i * 1e9 / fps)
        valid = not (100 <= i < 110)
        x = 50 + speed * i / fps
        out.append(Observation(i, t_ns, 2, x if valid else -1.0, 200.0 if valid else -1.0,
                               0.0, 1000.0 if valid else 0.0, speed, 0.0, 0.0, 1 / fps, valid))
    return out


def offline(args):
    obs = synthetic_observations()
    task = DistanceTask(goal=args.goal)
    outs = run_task(task, obs)
    goal = [o for o in outs if o.events]
    print(f'{len(obs)} Observations in (straight walk, 400 px/s at 200 fps, frames 100-109 untracked)')
    print(f'{len(outs)} TaskOutputs out')
    for o in outs[::100]:
        print(f'  frame {o.frame_id:4d}  vars {o.vars}')
    for o in goal:
        print(f"  frame {o.frame_id:4d}  events {[e.name for e in o.events]}  (distance {o.vars['distance']:.1f})")

    # Commands: applied before the next observation, logged with its frame_id
    task.command('reset', trial=1)
    task.command('set_goal', goal=args.goal / 2)
    outs2 = run_task(task, obs[:300])
    print(f'after commands: command_log {task.command_log}')
    print(f"  trial {outs2[-1].vars['trial']}  goal {outs2[-1].vars['goal']}  "
          f"events at frames {[o.frame_id for o in outs2 if o.events]}")

    # Batching does not change the outputs
    a, b = DistanceTask(goal=args.goal), DistanceTask(goal=args.goal)
    one = run_task(a, obs)
    batched = sum((b.step_batch(obs[i:i + 7]) for i in range(0, len(obs), 7)), [])
    same = [o.vars for o in one] == [o.vars for o in batched]
    print(f'same outputs with batches of 7: {same}')
    common.report(offline=True, goal_frames=[o.frame_id for o in goal],
                  outputs=len(outs), commands=len(task.command_log), batch_independent=same)


# ---------------------------------------------------------------------------
# Live
# ---------------------------------------------------------------------------

class TaskExample(common.ExampleWindow):
    def __init__(self, args):
        vt = common.make_video_thread(args)
        self.task = DistanceTask(goal=args.goal)
        vt.add_task(self.task)                 # before start(): no observation is missed
        super().__init__('Example 6: task logic', args, vt,
                         intro='Input: every Observation, in order.  Output: TaskOutput '
                               '(events, vars) per observation; commands at frame boundaries.')
        self.trial = 0
        self.goal = args.goal
        vt.task_updated.connect(self.on_task_updated)    # newest TaskOutput, display rate
        vt.event_emitted.connect(lambda e: self.log(f'EVENT {e.name} at frame {e.frame_id} '
                                                    f'(trial {self.trial})'))
        self.key('r', 'new trial (reset command)', self.new_trial)
        self.key('+', 'goal +500 px', lambda: self.set_goal(self.goal + 500))
        self.key('-', 'goal -500 px', lambda: self.set_goal(max(500, self.goal - 500)))
        if args.reset_every:
            self.every(int(args.reset_every * 1000), self.new_trial)
        self.start()

    def new_trial(self):
        self.trial += 1
        self.task.command('reset', trial=self.trial)
        self.log(f'command reset(trial={self.trial})')

    def set_goal(self, goal):
        self.goal = goal
        self.task.command('set_goal', goal=goal)
        self.log(f'command set_goal({goal:.0f})')

    def on_task_updated(self, name, out):
        latest = self.video_thread.task_output(name)
        lag_ms = (now_ns() - out.t_capture_ns) / 1e6
        v = out.vars
        bar = '#' * int(30 * min(v['distance'] / v['goal'], 1.0))
        self.set_status(
            f'task \'{name}\'   newest output\n'
            f'  frame_id   {out.frame_id}\n'
            f'  trial      {v["trial"]}\n'
            f'  distance   {v["distance"]:8.1f} px\n'
            f'  goal       {v["goal"]:8.0f} px\n'
            f'  [{bar:30s}]\n\n'
            f'lag behind capture   {lag_ms:6.1f} ms\n'
            f'output age (display) {latest.age_ns() / 1e6 if latest else float("nan"):6.1f} ms\n'
            f'commands applied     {len(self.task.command_log)}')

    def finish(self):
        t = self.video_thread.tasks['distance']
        events = [e for e in self.video_thread.events.events() if e.source == 'distance']
        common.report(offline=False, rows=len(t['log']), frames=len(self.video_thread.frame_log),
                      goal_events=len(events), commands=[(f, n) for f, n, _ in self.task.command_log],
                      queue_overflow=t['conn'].overflow)


if __name__ == '__main__':
    p = common.parser(__doc__)
    p.add_argument('--offline', action='store_true', help='run the task on synthetic Observations, no video')
    p.add_argument('--goal', type=float, default=1000.0, help='distance goal (px)')
    p.add_argument('--reset-every', type=float, default=0.0, help='start a new trial every N s (0: only with [r])')
    args = p.parse_args()
    if args.offline:
        offline(args)
    else:
        common.run(lambda: TaskExample(args))
