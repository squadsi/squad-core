"use client";
import Link from "next/link";
import type { ReactNode } from "react";

/** Link used everywhere inside the Ops shell (client-side navigation; every
 * route is an Ops page under the same root layout). */
export function OpsLink({ href, className, title, dir, children, onClick }: {
  href: string; className?: string; title?: string; dir?: string; children: ReactNode; onClick?: () => void;
}) {
  return <Link href={href} className={className} title={title} dir={dir} onClick={onClick}>{children}</Link>;
}

/** Programmatic counterpart of OpsLink (palette, clickable rows). */
export function goTo(href: string, push: (h: string) => void) {
  push(href);
}
