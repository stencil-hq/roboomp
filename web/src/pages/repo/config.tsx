// Config tab: the resolved RepoProfile rendered for reading, section by
// section, plus the manifest path and the raw JSON. Read-only: config is
// operator-owned (robomp.toml), so this page never edits it.

import { Badge, Button, Callout, Chip, CodeBlock, CopyButton, Facts, Highlight, Pane, Table, Td, Th } from "@stencil-hq/ui";
import { createMemo, createSignal, For, type JSX, Show } from "solid-js";
import { fmtDuration } from "../../api/format";
import type { RepoDetailResponse } from "../../api/types";
import { Loading, Unreachable } from "../../app/kit";
import { asProfile, type BuildStep, fmtBytes, modelPool, type ResolvedProfile, stageLabel, stepCommand, stepConditions } from "./model";

export function ConfigTab(props: { detail: RepoDetailResponse | undefined; error: string | undefined; onRetry: () => void }) {
  const [raw, setRaw] = createSignal(false);
  const profile = () => (props.detail ? asProfile(props.detail.profile) : null);
  const json = createMemo(() => (raw() && props.detail ? JSON.stringify(props.detail.profile, null, 2) : ""));
  return (
    <Show
      when={props.detail}
      fallback={
        <Pane code="CFG" title="Manifest">
          <Show when={props.error !== undefined} fallback={<Loading lines={6} />}>
            <Unreachable what="the configuration" detail={props.error} onRetry={props.onRetry} />
          </Show>
        </Pane>
      }
    >
      {(detail) => (
        <>
          <Pane
            code="CFG"
            title="Manifest"
            tools={
              <Button size="sm" variant={raw() ? "primary" : "secondary"} aria-pressed={raw()} icon="file" onClick={() => setRaw(!raw())}>
                {raw() ? "Hide raw" : "View raw"}
              </Button>
            }
          >
            <p class="re-manifest">
              <span class="mono">{detail().manifest_path ?? "none: configured from the environment only"}</span>
              <Show when={detail().manifest_path}>{(path) => <CopyButton text={path()} label="Copy manifest path" size="sm" />}</Show>
            </p>
            <p class="re-sub">
              Resolved from every layer (defaults, profile, repo table). Edit the manifest and run <code class="console-code">robomp config check</code>; secrets in{" "}
              <code class="console-code">workspace.env</code> and home files are withheld.
            </p>
            <Show when={raw()}>
              <CodeBlock class="console-code-scroll re-raw" filename="profile.json" copy={json()}>
                <Highlight code={json()} />
              </CodeBlock>
            </Show>
            <Show when={!profile()}>
              <Callout tone="purple">This profile does not have the expected shape; showing the raw JSON is the only safe view. Use “View raw”.</Callout>
            </Show>
          </Pane>
          <Show when={profile()}>{(p) => <ProfileSections p={p()} />}</Show>
        </>
      )}
    </Show>
  );
}

type Fact = { label: string; value: JSX.Element; mono?: boolean };

function ProfileSections(props: { p: ResolvedProfile }) {
  const p = () => props.p;
  const pool = () => modelPool(p().agent.model);

  // Each sheet is built once; its values are live expressions over the polled profile.
  const agent: Fact[] = [
    {
      label: "Model pool",
      value: (
        <Show when={pool().length} fallback={<Inherited>instance [agent] model</Inherited>}>
          <Chips values={pool()} />
        </Show>
      ),
    },
    { label: "Provider", value: <>{p().agent.provider ?? <Inherited>instance default</Inherited>}</> },
    { label: "Thinking", value: <>{p().agent.thinking ?? <Inherited>instance default</Inherited>}</> },
    {
      label: "Maintainers",
      value: (
        <Show when={p().maintainers} fallback={<Inherited>instance [bot] maintainers</Inherited>}>
          {(names) => <Chips values={names()} empty="none" />}
        </Show>
      ),
    },
    {
      label: "Reviewer bots",
      value: (
        <Show when={p().reviewer_bots} fallback={<Inherited>instance [bot] reviewer_bots</Inherited>}>
          {(names) => <Chips values={names()} empty="none" />}
        </Show>
      ),
    },
  ];
  const toolchains: Fact[] = [
    { label: "Tools", value: <Chips values={Object.entries(p().toolchains.tools).map(([tool, version]) => `${tool} ${version}`)} empty="none" /> },
    { label: "rustup", value: <>{p().toolchains.rustup ? "installed" : "no"}</> },
    { label: "Prepend shims", value: <Chips values={Object.entries(p().toolchains.prepend_shims).map(([shim, target]) => `${shim} → ${target}`)} empty="none" /> },
    { label: "Append shims", value: <Chips values={Object.entries(p().toolchains.append_shims).map(([shim, target]) => `${shim} → ${target}`)} empty="none" /> },
  ];
  const workspace: Fact[] = [
    { label: "Reclaim dirs", value: <Chips values={p().workspace.reclaim_dirs} empty="none" /> },
    { label: "Reclaim depth", value: <>{p().workspace.reclaim_max_depth}</> },
    { label: "Env (values withheld)", value: <Chips values={Object.keys(p().workspace.env)} empty="none" /> },
    { label: "Home files", value: <Chips values={Object.keys(p().workspace.home_files)} empty="none" /> },
  ];
  const triage: Fact[] = [
    { label: "Primary types", value: <Chips values={p().triage.primary_types} /> },
    { label: "Auto-PR types", value: <Chips values={p().triage.auto_pr_types} empty="none" /> },
    { label: "Priority required for", value: <Chips values={p().triage.priority_required_types} empty="none" /> },
    { label: "Priority labels", value: <Chips values={p().triage.priority_labels} empty="none" /> },
    { label: "Area labels", value: <Chips values={p().triage.area_labels} empty="none" /> },
    { label: "Platform labels", value: <Chips values={p().triage.platform_labels} empty="none" /> },
    { label: "Custom dimensions", value: <Chips values={Object.entries(p().triage.custom_dimensions).map(([name, d]) => `${name}: ${d.prefix}*`)} empty="none" /> },
    {
      label: "Status labels",
      value: (
        <Chips
          values={[p().triage.triaged_label, p().triage.needs_info_label, p().triage.duplicate_label].filter((label): label is string => label !== null)}
          empty="disabled"
        />
      ),
    },
  ];
  const review: Fact[] = [
    { label: "Rank labels", value: <Chips values={p().pr_review.rank_labels} empty="none" /> },
    { label: "Type labels", value: <Chips values={p().pr_review.type_labels} empty="none" /> },
    {
      label: "Area labels",
      value: (
        <Show when={p().pr_review.area_labels} fallback={<Inherited>same as triage</Inherited>}>
          {(labels) => <Chips values={labels()} empty="none" />}
        </Show>
      ),
    },
    { label: "Skips bots", value: <Chips values={p().pr_review.skip_bots} empty="none" /> },
    { label: "Triaged label", value: <>{p().pr_review.triaged_label ?? <Inherited>disabled</Inherited>}</> },
    { label: "Fix PR template", value: <Chips values={p().pr_template.required_sections} empty="no required sections" /> },
    {
      label: "Feature PR template",
      value: (
        <Show when={p().pr_template.feature_sections} fallback={<Inherited>same as fix PRs</Inherited>}>
          {(sections) => <Chips values={sections()} empty="no required sections" />}
        </Show>
      ),
    },
    { label: "Branch prefix", mono: true, value: <>{p().pr_template.branch_prefix}/</> },
    { label: "Closing keyword", value: <>{p().pr_template.require_closing_keyword ? "required" : "optional"}</> },
  ];
  const release: Fact[] = [
    { label: "Tag prefix", mono: true, value: <>{p().release.tag_prefix || "none"}</> },
    { label: "Commit prefix", mono: true, value: <>{p().release.commit_prefix}</> },
    { label: "Max rounds", value: <>{p().release.max_rounds}</> },
    { label: "Task timeout", value: <>{fmtDuration(p().release.task_timeout_seconds)}</> },
    {
      label: "Models",
      value: (
        <Show when={p().release.models.length} fallback={<Inherited>instance release pool</Inherited>}>
          <Chips values={p().release.models} />
        </Show>
      ),
    },
    { label: "Max image size", value: <>{fmtBytes(p().media.max_image_bytes)}</> },
  ];
  const prompts: Fact[] = [
    { label: "Manifest fragments", value: <Chips values={Object.keys(p().prompt_fragments)} empty="none" /> },
    { label: "Repository fragments", value: <>{p().load_repo_prompt_fragments ? "loaded from the default branch" : "off"}</> },
  ];

  return (
    <>
      <Show when={!p().enabled}>
        <Pane>
          <Callout tone="red" lead="Disabled.">
            This repository's profile sets <code class="console-code">enabled = false</code>; roboomp ignores its webhooks.
          </Callout>
        </Pane>
      </Show>

      <Pane code="CFG-01" title="Agent" foot="Model pool and thinking level for runs in this repo">
        <Facts items={agent} columns={2} />
      </Pane>

      <Pane code="CFG-02" title="Toolchains" foot="Installed by robomp provision under the toolchains root">
        <Facts items={toolchains} columns={2} />
      </Pane>

      <Pane code="CFG-03" title="Workspace" bleed foot="Bootstrap runs before every agent session · caches are exported through env vars">
        <h3 class="re-subhead stencil">Bootstrap</h3>
        <StepTable steps={p().workspace.bootstrap} kind="bootstrap" />
        <h3 class="re-subhead stencil">Caches</h3>
        <Show when={p().workspace.shared_caches.length + p().workspace.private_caches.length} fallback={<p class="re-none">No shared or private caches.</p>}>
          <Table dense aria-label="Caches">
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
        <h3 class="re-subhead stencil">Housekeeping</h3>
        <div class="re-pad">
          <Facts items={workspace} columns={2} />
        </div>
      </Pane>

      <Pane code="CFG-04" title="Gates" bleed foot="Checks roboomp runs before it pushes, opens a PR or retags">
        <StepTable steps={p().gates} kind="gate" />
      </Pane>

      <Pane code="CFG-05" title="Artifact caches" bleed foot="Build outputs keyed by git tree hashes and restored into workspaces">
        <Show when={p().artifact_caches.length} fallback={<p class="re-none">No artifact caches.</p>}>
          <Table dense aria-label="Artifact caches">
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
                          <span class="re-inline">
                            <Badge>Repository</Badge>
                            <span class="console-quiet">defined on the default branch</span>
                          </span>
                        }
                      >
                        <span class="mono">
                          {cache.key_paths.join(", ")} <span class="console-quiet">→</span> {cache.output_dir}
                        </span>
                      </Show>
                    </Td>
                    <Td>
                      <Show when={cache.build_on_miss} fallback={<span class="console-quiet">no</span>}>
                        <span class="mono">{cache.build_command.length ? cache.build_command.join(" ") : "repository build"}</span>
                        <span class="console-quiet"> · {fmtDuration(cache.build_timeout)}</span>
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
      </Pane>

      <Pane code="CFG-06" title="Triage" foot="Label taxonomy for issues">
        <Facts items={triage} columns={2} />
      </Pane>

      <Pane code="CFG-07" title="PR review" tools={<Switched on={p().pr_review.enabled} />} foot="Reviews and labels for incoming pull requests">
        <Facts items={review} columns={2} />
      </Pane>

      <Pane code="CFG-08" title="Release and media" tools={<Switched on={p().release.enabled} />} foot="Release sentinel: fixes red CI on version bumps and retags · images in bot-authored bodies upload as attachments">
        <Facts items={release} columns={2} />
      </Pane>

      <Pane code="CFG-09" title="Prompt layers" foot="Template lookup order: the first directory holding a template wins, the bundled set is last">
        <ol class="re-layers">
          <For each={p().prompts_dirs}>
            {(dir) => (
              <li>
                <span class="mono">{dir}</span>
                <span class="console-quiet">override directory</span>
              </li>
            )}
          </For>
          <li>
            <span>Bundled templates</span>
            <span class="console-quiet">built into roboomp</span>
          </li>
        </ol>
        <Facts items={prompts} columns={2} />
      </Pane>
    </>
  );
}

// ─── Building blocks ───

function Switched(props: { on: boolean }) {
  return (
    <Badge tone={props.on ? "blue" : "neutral"} dot>
      {props.on ? "On" : "Off"}
    </Badge>
  );
}

function Chips(props: { values: readonly string[]; empty?: string }) {
  return (
    <Show when={props.values.length} fallback={<span class="console-quiet">{props.empty ?? "—"}</span>}>
      <span class="re-chips">
        <For each={props.values}>{(value) => <Chip>{value}</Chip>}</For>
      </span>
    </Show>
  );
}

/** A value this repo does not set: where it comes from instead. */
function Inherited(props: { children: JSX.Element }) {
  return <span class="re-inherited">{props.children}</span>;
}

function StepTable(props: { steps: readonly (BuildStep & { timeout: number; on?: string[]; mutates?: boolean; best_effort?: boolean; when_package_json_script?: string | null })[]; kind: "gate" | "bootstrap" }) {
  return (
    <Show when={props.steps.length} fallback={<p class="re-none">{props.kind === "gate" ? "No gates: roboomp pushes without running checks." : "No bootstrap steps."}</p>}>
      <Table dense aria-label={props.kind === "gate" ? "Gates" : "Bootstrap steps"}>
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
                  <Td wrap>
                    <Show
                      when={!command.recipe}
                      fallback={
                        <span class="re-inline">
                          <Badge>Recipe</Badge>
                          <code class="mono">{command.text}</code>
                        </span>
                      }
                    >
                      <code class="re-cmd mono">{command.text}</code>
                    </Show>
                  </Td>
                  <Td>
                    <span class="re-inline">
                      <Show when={step.on} fallback={<span class="console-quiet">every session</span>}>
                        <For each={step.on}>{(stage) => <Chip>{stageLabel(stage)}</Chip>}</For>
                      </Show>
                      <For each={conditions}>{(condition) => <span class="console-quiet">{condition}</span>}</For>
                    </span>
                  </Td>
                  <Td num>{fmtDuration(step.timeout)}</Td>
                  <Td>
                    {props.kind === "gate" ? (
                      step.mutates ? (
                        <Badge tone="purple">Mutates tree</Badge>
                      ) : (
                        <span class="console-quiet">read-only</span>
                      )
                    ) : step.best_effort ? (
                      <span class="console-quiet">continue</span>
                    ) : (
                      <Badge tone="purple">Fails the run</Badge>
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
