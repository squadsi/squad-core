"use client";

import { useEffect, useState } from "react";
import { BASE_PATH, CSRF_HEADERS } from "@/lib/api";
import { BrandMark } from "@/v2/BrandMark";

export default function AdminLoginPage() {
  const [token, setToken] = useState("");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const [reason, setReason] = useState("");

  useEffect(() => {
    const r = new URLSearchParams(window.location.search).get("reason") || "";
    setReason(
      r === "forbidden"
        ? "This session is not an operator (super-admin) session. Sign in with an operator account."
        : r === "expired"
          ? "Your session expired. Sign in again to see live data."
          : "",
    );
  }, []);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setLoading(true);
    setError("");
    try {
      const resp = await fetch("/auth/admin-login", {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json", ...CSRF_HEADERS },
        body: JSON.stringify({ admin_token: token }),
      });
      if (!resp.ok) {
        setError(
          resp.status === 401
            ? "Invalid admin token."
            : resp.status === 403
              ? "Token sign-in is disabled. Use Continue with Google."
              : `Login failed (HTTP ${resp.status}).`
        );
        setLoading(false);
        return;
      }
      // The server set an HttpOnly admin_token cookie; nothing to store here.
      setToken("");
      window.location.href = BASE_PATH || "/";
    } catch {
      setError("Network error. Try again.");
      setLoading(false);
    }
  }

  // English-only page: pin LTR even when the shared root is RTL (ops_lang=ar).
  return (
    <div
      dir="ltr"
      lang="en"
      style={{
        minHeight: "100vh",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        background: "#12100E",
        color: "#FAF7F2",
        fontFamily: "var(--font-inter), system-ui, sans-serif",
        padding: "max(16px, env(safe-area-inset-top)) max(16px, env(safe-area-inset-right)) max(16px, env(safe-area-inset-bottom)) max(16px, env(safe-area-inset-left))",
        boxSizing: "border-box",
      }}
    >
      <form
        onSubmit={submit}
        style={{
          width: "100%",
          maxWidth: 360,
          boxSizing: "border-box",
          padding: 28,
          background: "#1C1915",
          border: "1px solid #2E2924",
          borderRadius: 12,
          display: "flex",
          flexDirection: "column",
          gap: 14,
        }}
      >
        <span style={{ color: "#FF6A3D", display: "block" }}><BrandMark size={36} /></span>
        <h1 style={{ fontSize: 18, margin: 0 }}>squad-core — Ops Center</h1>
        <p style={{ fontSize: 13, color: "#A39A90", margin: 0 }}>
          Sign in with your authorised Google account. Only allowlisted admin
          emails are granted access.
        </p>
        {reason && (
          <div
            role="alert"
            style={{ fontSize: 13, color: "#fbbf24", border: "1px solid #78350f", background: "#1c1406", borderRadius: 8, padding: "8px 10px" }}
          >
            {reason}
          </div>
        )}

        <a
          href="/auth/google?dest=admin"
          style={{
            display: "block",
            textAlign: "center",
            padding: "10px 12px",
            borderRadius: 8,
            background: "#fff",
            color: "#111",
            fontSize: 14,
            fontWeight: 600,
            textDecoration: "none",
          }}
        >
          Continue with Google
        </a>

        <div
          style={{
            display: "flex",
            alignItems: "center",
            gap: 8,
            color: "#8A8178",
            fontSize: 12,
          }}
        >
          <span style={{ flex: 1, height: 1, background: "#2E2924" }} />
          break-glass token
          <span style={{ flex: 1, height: 1, background: "#2E2924" }} />
        </div>

        <input
          type="password"
          autoFocus
          value={token}
          onChange={(e) => setToken(e.target.value)}
          placeholder="Admin token"
          style={{
            padding: "10px 12px",
            borderRadius: 8,
            border: "1px solid #3B342D",
            background: "#12100E",
            color: "#FAF7F2",
            fontSize: 14,
          }}
        />
        {error && (
          <div style={{ color: "#ff6b6b", fontSize: 13 }}>{error}</div>
        )}
        <button
          type="submit"
          disabled={loading || !token}
          style={{
            padding: "10px 12px",
            borderRadius: 8,
            border: "none",
            background: loading || !token ? "#3B342D" : "#F04E23",
            color: loading || !token ? "#A39A90" : "#17130F",
            fontWeight: 600,
            fontSize: 14,
            cursor: loading || !token ? "default" : "pointer",
          }}
        >
          {loading ? "Signing in…" : "Sign in"}
        </button>
      </form>
    </div>
  );
}
