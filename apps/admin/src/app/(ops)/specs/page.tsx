"use client";
import { useSearchParams } from "next/navigation";
import { Suspense } from "react";
import { FILTERS, SpecsView, type Filter } from "@/v2/specs";

function Inner() {
  const p = useSearchParams();
  // ?filter= (current) or ?status= (old /triage?status=… links).
  const q = (p.get("filter") || p.get("status") || "") as Filter;
  return <SpecsView initial={FILTERS.includes(q) ? q : "active"} />;
}

export default function SpecsPage() {
  return <Suspense fallback={null}><Inner /></Suspense>;
}
