# Side-agent playbooks

Each side agent has one living playbook. It holds scenarios, heuristics, and rules for when and how to take part.
The agent reads it at every turn. We revise it as we run agents and notice problems, and the agents revise it too.

| File | Agent |
| --- | --- |
| [manager.md](manager.md) | Manager: always-on overseer of the run |
| [advisor.md](advisor.md) | Advisor: judgment on evidence, writes job, Hillclimb and Glyph monitors |
| [visualizer.md](visualizer.md) | Visualizer: panels and their data monitors |

## How playbooks live and change

- **Seed vs live.** These files are the shipped seed. At runtime each playbook is a journaled document of kind
  `agent.playbook`, in workspace scope, so lessons persist across runs. Each revision checks the expected revision
  number, records its cause and author, and can be rolled back. Every turn records the playbook revision it used.
- **Who edits what:**
  - **The agent itself.** It may append to its own **Lessons** section at any time. A lesson cites the journal facts
    that taught it.
  - **The agent proposing changes.** It may propose edits to its **Heuristics** or **Scenarios**. These apply
    automatically only when they are marked `provisional` and the run's profile allows self-tuning. Otherwise they
    become an approval for the user.
  - **Manager** may propose edits to the other agents' playbooks under the same rules.
  - **The user and the team** may edit anything. A team edit to a seed file ships with the next pack.
- **Promotion.** A provisional heuristic that holds up across runs gets promoted, by the user or by an evaluation
  run, and loses its `provisional` tag. One that is contradicted by later evidence is struck out, with the reason
  noted, and not silently deleted.
- **Format rules,** so agents can edit reliably:
  - keep the section headings fixed;
  - one heuristic per bullet, each with a stable id (`M-H3`);
  - each scenario is one table row with a stable id (`M-S4`);
  - each lesson is dated and cites its facts.
- **Size.** Each playbook stays under about 400 lines. When Lessons grow past 40 entries, the agent consolidates
  them into heuristics through a proposal, and the lessons it consolidated are archived.
