// Config tab: the resolved RepoProfile rendered for reading, section by
// section, plus the manifest path and the raw JSON. Read-only: config is
// operator-owned (robomp.toml), so this page never edits it.

import { createSignal, For, type JSX, Show } from "solid-js";
import { fmtDuration } from "../../api/format";
import type { RepoDetailResponse } from "../../api/types";
import { Badge, Button, Callout, Card, CardHeader, Chip, CodeBlock, CopyButton, EmptyState, Icon, Table, Td, Th } from "../../ui";
import { asProfile, type BuildStep, fmtBytes, modelPool, type ResolvedProfile, stageLabel, stepCommand, stepConditions } from "./model";

export function ConfigTab(props: { detail: RepoDetailResponse | undefined; error: boolean }) {
  const [raw, setRaw] = createSignal(false);
  const profile = () => (props.detail ? asProfile(props.detail.profile) : null);
  return (
    <Show
      when={props.detail}
      fallback={
        <Card>
          <EmptyState compact icon={props.error ? "alert" : undefined} title={props.error ? "The roboomp server is unreachable" : "Loading…"} />
        </Card>
      }
    >
      {(detail) => (
        <div class="rb-stack">
          <Card class="rd-manifest rb-rise rb-stagger-1">
            <div class="rd-manifest-main">
              <span class="rb-micro">Manifest</span>
              <span class="rd-manifest-path rb-mono">{detail().manifest_path ?? "none: configured from the environment only"}</span>
            </div>
            <div class="rb-row">
              <Show when={detail().manifest_path}>
                <CopyButton text={detail().manifest_path!} label="Copy manifest path" />
              </Show>
              <Button size="sm" variant={raw() ? "primary" : "secondary"} aria-pressed={raw()} icon={<Icon name="file" size={14} />} onClick={() => setRaw(!raw())}>
                {raw() ? "Hide raw" : "View raw"}
              </Button>
            </div>
            <p class="rd-manifest-note rb-muted">
              Resolved from every layer (defaults, profile, repo table). Edit the manifest and run <code class="rb-mono">robomp config check</code>; secrets in{" "}
              <code class="rb-mono">workspace.env</code> and home files are withheld.
            </p>
          </Card>

          <Show when={raw()}>
            <CodeBlock filename="profile.json" copy scroll class="rb-rise">
              {JSON.stringify(detail().profile, null, 2)}
            </CodeBlock>
          </Show>

          <Show when={profile()} fallback={<Callout tone="warning">This profile does not have the expected shape; showing the raw JSON is the only safe view. Use “View raw”.</Callout>}>
            {(p) => <ProfileSections p={p()} />}
          </Show>
        </div>
      )}
    </Show>
  );
}

function ProfileSections(props: { p: ResolvedProfile }) {
  const p = () => props.p;
  const pool = () => modelPool(p().agent.model);
  return (
    <>
      <Show when={!p().enabled}>
        <Callout tone="warning" lead="Disabled.">
          This repository's profile sets <code class="rb-mono">enabled = false</code>; roboomp ignores its webhooks.
        </Callout>
      </Show>

      <div class="rd-config-grid">
        <Section title="Agent" sub="Model pool and thinking level for runs in this repo" stagger={2}>
          <KV>
            <Pair label="Model pool">
              <Show when={pool().length} fallback={<Inherited>instance [agent] model</Inherited>}>
                <Chips values={pool()} />
              </Show>
            </Pair>
            <Pair label="Provider">{p().agent.provider ?? <Inherited>instance default</Inherited>}</Pair>
            <Pair label="Thinking">{p().agent.thinking ?? <Inherited>instance default</Inherited>}</Pair>
            <Pair label="Maintainers">
              <Show when={p().maintainers} fallback={<Inherited>instance [bot] maintainers</Inherited>}>
                <Chips values={p().maintainers!} empty="none" />
              </Show>
            </Pair>
            <Pair label="Reviewer bots">
              <Show when={p().reviewer_bots} fallback={<Inherited>instance [bot] reviewer_bots</Inherited>}>
                <Chips values={p().reviewer_bots!} empty="none" />
              </Show>
            </Pair>
          </KV>
        </Section>

        <Section title="Toolchains" sub="Installed by robomp provision under the toolchains root" stagger={3}>
          <KV>
            <Pair label="Tools">
              <Chips values={Object.entries(p().toolchains.tools).map(([tool, version]) => `${tool} ${version}`)} empty="none" />
            </Pair>
            <Pair label="rustup">{p().toolchains.rustup ? "installed" : "no"}</Pair>
            <Pair label="Prepend shims">
              <Chips values={Object.entries(p().toolchains.prepend_shims).map(([shim, target]) => `${shim} → ${target}`)} empty="none" />
            </Pair>
            <Pair label="Append shims">
              <Chips values={Object.entries(p().toolchains.append_shims).map(([shim, target]) => `${shim} → ${target}`)} empty="none" />
            </Pair>
          </KV>
        </Section>
      </div>

      <Section title="Workspace" sub="Bootstrap runs before every agent session; caches are exported through env vars" stagger={4} flush>
        <SubHead>Bootstrap</SubHead>
        <StepTable steps={p().workspace.bootstrap} kind="bootstrap" />
        <SubHead>Caches</SubHead>
        <Show when={p().workspace.shared_caches.length + p().workspace.private_caches.length} fallback={<None>No shared or private caches.</None>}>
          <Table dense>
            <thead>
              <tr>
                <Th>Name</Th>
                <Th>Scope</Th>
                <Th>Path</Th>
                <Th>Env</Th>
              </tr>
            </thead>
            <tbody>
              <For each={p().workspace.shared_caches}>
                {(cache) => (
                  <tr>
                    <Td primary mono>
                      {cache.name}
                    </Td>
                    <Td>Shared</Td>
                    <Td mono>{cache.path}</Td>
                    <Td mono>{cache.env}</Td>
                  </tr>
                )}
              </For>
              <For each={p().workspace.private_caches}>
                {(cache) => (
                  <tr>
                    <Td primary mono>
                      {cache.name}
                    </Td>
                    <Td>Per workspace</Td>
                    <Td mono>{cache.relpath}</Td>
                    <Td mono>{cache.env}</Td>
                  </tr>
                )}
              </For>
            </tbody>
          </Table>
        </Show>
        <div class="rd-section-pad">
          <KV>
            <Pair label="Reclaim dirs">
              <Chips values={p().workspace.reclaim_dirs} empty="none" />
            </Pair>
            <Pair label="Reclaim depth">{p().workspace.reclaim_max_depth}</Pair>
            <Pair label="Env (values withheld)">
              <Chips values={Object.keys(p().workspace.env)} empty="none" />
            </Pair>
            <Pair label="Home files">
              <Chips values={Object.keys(p().workspace.home_files)} empty="none" />
            </Pair>
          </KV>
        </div>
      </Section>

      <Section title="Gates" sub="Checks roboomp runs before it pushes, opens a PR or retags" stagger={5} flush>
        <StepTable steps={p().gates} kind="gate" />
      </Section>

      <Section title="Artifact caches" sub="Build outputs keyed by git tree hashes and restored into workspaces" stagger={6} flush>
        <Show when={p().artifact_caches.length} fallback={<None>No artifact caches.</None>}>
          <Table dense>
            <thead>
              <tr>
                <Th>Name</Th>
                <Th>Definition</Th>
                <Th>Build on miss</Th>
                <Th num>Entries</Th>
                <Th num>Max size</Th>
              </tr>
            </thead>
            <tbody>
              <For each={p().artifact_caches}>
                {(cache) => (
                  <tr>
                    <Td primary mono>
                      {cache.name}
                    </Td>
                    <Td>
                      <Show
                        when={!cache.from_repo}
                        fallback={
                          <span class="rd-def">
                            <Badge>Repository</Badge>
                            <span class="rb-muted">defined on the default branch</span>
                          </span>
                        }
                      >
                        <span class="rd-def rb-mono">
                          {cache.key_paths.join(", ")} <span class="rb-muted">→</span> {cache.output_dir}
                        </span>
                      </Show>
                    </Td>
                    <Td>
                      <Show when={cache.build_on_miss} fallback={<span class="rb-muted">no</span>}>
                        <span class="rb-mono">{cache.build_command.length ? cache.build_command.join(" ") : "repository build"}</span>
                        <span class="rb-muted"> · {fmtDuration(cache.build_timeout)}</span>
                      </Show>
                    </Td>
                    <Td num>{cache.max_entries_per_repo}</Td>
                    <Td num>{fmtBytes(cache.max_bytes)}</Td>
                  </tr>
                )}
              </For>
            </tbody>
          </Table>
        </Show>
      </Section>

      <div class="rd-config-grid">
        <Section title="Triage" sub="Label taxonomy for issues" stagger={7}>
          <KV wide>
            <Pair label="Primary types">
              <Chips values={p().triage.primary_types} />
            </Pair>
            <Pair label="Auto-PR types">
              <Chips values={p().triage.auto_pr_types} empty="none" />
            </Pair>
            <Pair label="Priority required for">
              <Chips values={p().triage.priority_required_types} empty="none" />
            </Pair>
            <Pair label="Priority labels">
              <Chips values={p().triage.priority_labels} empty="none" />
            </Pair>
            <Pair label="Area labels">
              <Chips values={p().triage.area_labels} empty="none" />
            </Pair>
            <Pair label="Platform labels">
              <Chips values={p().triage.platform_labels} empty="none" />
            </Pair>
            <Pair label="Custom dimensions">
              <Chips values={Object.entries(p().triage.custom_dimensions).map(([name, d]) => `${name}: ${d.prefix}*`)} empty="none" />
            </Pair>
            <Pair label="Status labels">
              <Chips
                values={[p().triage.triaged_label, p().triage.needs_info_label, p().triage.duplicate_label].filter((label): label is string => label !== null)}
                empty="disabled"
              />
            </Pair>
          </KV>
        </Section>

        <Section
          title={
            <>
              PR review
              <Badge tone={p().pr_review.enabled ? "success" : "neutral"} dot>
                {p().pr_review.enabled ? "On" : "Off"}
              </Badge>
            </>
          }
          sub="Reviews and labels for incoming pull requests"
          stagger={8}
        >
          <KV wide>
            <Pair label="Rank labels">
              <Chips values={p().pr_review.rank_labels} empty="none" />
            </Pair>
            <Pair label="Type labels">
              <Chips values={p().pr_review.type_labels} empty="none" />
            </Pair>
            <Pair label="Area labels">
              <Show when={p().pr_review.area_labels} fallback={<Inherited>same as triage</Inherited>}>
                <Chips values={p().pr_review.area_labels!} empty="none" />
              </Show>
            </Pair>
            <Pair label="Skips bots">
              <Chips values={p().pr_review.skip_bots} empty="none" />
            </Pair>
            <Pair label="Triaged label">{p().pr_review.triaged_label ?? <Inherited>disabled</Inherited>}</Pair>
            <Pair label="Fix PR template">
              <Chips values={p().pr_template.required_sections} empty="no required sections" />
            </Pair>
            <Pair label="Feature PR template">
              <Show when={p().pr_template.feature_sections} fallback={<Inherited>same as fix PRs</Inherited>}>
                <Chips values={p().pr_template.feature_sections!} empty="no required sections" />
              </Show>
            </Pair>
            <Pair label="Branch prefix">{p().pr_template.branch_prefix}/</Pair>
            <Pair label="Closing keyword">{p().pr_template.require_closing_keyword ? "required" : "optional"}</Pair>
          </KV>
        </Section>
      </div>

      <div class="rd-config-grid">
        <Section
          title={
            <>
              Release
              <Badge tone={p().release.enabled ? "success" : "neutral"} dot>
                {p().release.enabled ? "On" : "Off"}
              </Badge>
            </>
          }
          sub="Release sentinel: fixes red CI on version bumps and retags"
          stagger={9}
        >
          <KV>
            <Pair label="Tag prefix">{p().release.tag_prefix || "none"}</Pair>
            <Pair label="Commit prefix">{p().release.commit_prefix}</Pair>
            <Pair label="Max rounds">{p().release.max_rounds}</Pair>
            <Pair label="Task timeout">{fmtDuration(p().release.task_timeout_seconds)}</Pair>
            <Pair label="Models">
              <Show when={p().release.models.length} fallback={<Inherited>instance release pool</Inherited>}>
                <Chips values={p().release.models} />
              </Show>
            </Pair>
          </KV>
        </Section>

        <Section title="Media" sub="Images in bot-authored bodies upload as GitHub attachments" stagger={10}>
          <KV>
            <Pair label="Max image size">{fmtBytes(p().media.max_image_bytes)}</Pair>
          </KV>
        </Section>
      </div>

      <Section title="Prompt layers" sub="Template lookup order: the first directory holding a template wins, the bundled set is last" stagger={11}>
        <ol class="rd-layers">
          <For each={p().prompts_dirs}>
            {(dir) => (
              <li>
                <span class="rb-mono">{dir}</span>
                <span class="rb-muted">override directory</span>
              </li>
            )}
          </For>
          <li>
            <span>Bundled templates</span>
            <span class="rb-muted">built into roboomp</span>
          </li>
        </ol>
        <KV>
          <Pair label="Manifest fragments">
            <Chips values={Object.keys(p().prompt_fragments)} empty="none" />
          </Pair>
          <Pair label="Repository fragments">{p().load_repo_prompt_fragments ? "loaded from the default branch" : "off"}</Pair>
        </KV>
      </Section>
    </>
  );
}

// ─── Building blocks ───

function Section(props: { title: JSX.Element; sub?: JSX.Element; stagger: number; flush?: boolean; children: JSX.Element }) {
  return (
    <Card flush class="rd-section rb-rise" style={{ "--i": props.stagger }}>
      <CardHeader title={props.title} sub={props.sub} />
      <div classList={{ "rd-section-body": !props.flush }}>{props.children}</div>
    </Card>
  );
}

function SubHead(props: { children: JSX.Element }) {
  return <h3 class="rd-subhead rb-micro">{props.children}</h3>;
}

function KV(props: { wide?: boolean; children: JSX.Element }) {
  return <dl class="rd-kv" classList={{ "rd-kv--wide": props.wide }}>{props.children}</dl>;
}

function Pair(props: { label: string; children: JSX.Element }) {
  return (
    <div>
      <dt>{props.label}</dt>
      <dd>{props.children}</dd>
    </div>
  );
}

function Chips(props: { values: readonly string[]; empty?: string }) {
  return (
    <Show when={props.values.length} fallback={<span class="rb-muted">{props.empty ?? "—"}</span>}>
      <span class="rd-chips">
        <For each={props.values}>{(value) => <Chip>{value}</Chip>}</For>
      </span>
    </Show>
  );
}

function Inherited(props: { children: JSX.Element }) {
  return <span class="rd-inherited">{props.children}</span>;
}

function None(props: { children: JSX.Element }) {
  return <p class="rd-none rb-muted">{props.children}</p>;
}

function StepTable(props: { steps: readonly (BuildStep & { timeout: number; on?: string[]; mutates?: boolean; best_effort?: boolean; when_package_json_script?: string | null })[]; kind: "gate" | "bootstrap" }) {
  return (
    <Show when={props.steps.length} fallback={<None>{props.kind === "gate" ? "No gates: roboomp pushes without running checks." : "No bootstrap steps."}</None>}>
      <Table dense>
        <thead>
          <tr>
            <Th>Name</Th>
            <Th>Command</Th>
            <Th>When</Th>
            <Th num>Timeout</Th>
            <Th>{props.kind === "gate" ? "Effect" : "On failure"}</Th>
          </tr>
        </thead>
        <tbody>
          <For each={props.steps}>
            {(step) => {
              const command = stepCommand(step);
              const conditions = stepConditions(step);
              return (
                <tr>
                  <Td primary mono>
                    {step.name}
                  </Td>
                  <Td class="rd-cmd-cell">
                    <Show when={!command.recipe} fallback={<span class="rd-def"><Badge>Recipe</Badge><code class="rb-mono">{command.text}</code></span>}>
                      <code class="rd-cmd rb-mono">{command.text}</code>
                    </Show>
                  </Td>
                  <Td>
                    <span class="rd-when">
                      <Show when={step.on} fallback={<span class="rb-muted">every session</span>}>
                        <For each={step.on}>{(stage) => <Chip>{stageLabel(stage)}</Chip>}</For>
                      </Show>
                      <For each={conditions}>{(condition) => <span class="rb-muted rd-cond">{condition}</span>}</For>
                    </span>
                  </Td>
                  <Td num>{fmtDuration(step.timeout)}</Td>
                  <Td>
                    {props.kind === "gate" ? (
                      step.mutates ? (
                        <Badge tone="warning">Mutates tree</Badge>
                      ) : (
                        <span class="rb-muted">read-only</span>
                      )
                    ) : step.best_effort ? (
                      <span class="rb-muted">continue</span>
                    ) : (
                      <Badge tone="warning">Fails the run</Badge>
                    )}
                  </Td>
                </tr>
              );
            }}
          </For>
        </tbody>
      </Table>
    </Show>
  );
}
