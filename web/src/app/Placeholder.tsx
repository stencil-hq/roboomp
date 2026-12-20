import type { JSX } from "solid-js";
import { Card, EmptyState, type IconName } from "../ui";
import { Page, PageHeader, useTitle } from "./layout";

/** Stand-in for pages that are not built yet; each page directory replaces it. */
export function Placeholder(props: { crumb: string; title: string; icon: IconName; children: JSX.Element }) {
  useTitle(() => props.title);
  return (
    <Page>
      <PageHeader crumb={props.crumb} title={props.title} />
      <Card class="rb-rise rb-stagger-1">
        <EmptyState icon={props.icon} title={`${props.title} is coming together`}>
          {props.children}
        </EmptyState>
      </Card>
    </Page>
  );
}
