import Link from 'next/link';
import {
  ArrowRight,
  BookOpen,
  Boxes,
  Cpu,
  ExternalLink,
  Layers,
  Network,
  ShieldCheck,
  Terminal,
  Zap,
} from 'lucide-react';
import { BASE_PATH, DOCKER_URL, REPO_URL } from '@/lib/layout.shared';

const quickstartCmd = `docker run -d --name sculta-gen -p 8000:8000 \\
  -v sculta-jobs:/data \\
  -e OPENAI_API_KEY="$OPENAI_API_KEY" \\
  matrunchyk/sculta-gen:latest --serve --dashboard`;

const features = [
  {
    icon: Boxes,
    title: 'Editable Parametric CAD',
    desc: 'Writes clean build.py scripts compiled with sculta 0.6.0 in a sandboxed subprocess (python -I, zero host secrets), then polishes PBR materials and renders 2×2 Cycles sheets in headless Blender.',
    href: '/docs/getting-started',
    label: 'Getting Started',
  },
  {
    icon: Network,
    title: 'Zero-API Subscriptions & connect',
    desc: 'Run on your own Codex, Claude Code, or Cursor Agent CLI locally via sculta-gen bridge — or invite friends to drain your queue with one outbound sculta-gen connect command over ngrok.',
    href: '/docs/subscriptions-and-connect',
    label: 'Subscription Guide',
  },
  {
    icon: Layers,
    title: 'Persistent Pool & 3D Rigging',
    desc: 'Upload 30+ images as paused, survive container restarts, auto-pause safely on 429 with per-worker cooldown isolation, and animate hinges, doors, and lights live in Three.js.',
    href: '/docs/job-pool-and-dashboard',
    label: 'Pool & Dashboard',
  },
];

const links = [
  { title: 'Getting Started', desc: 'Docker, Compose, native install & outputs', href: '/docs/getting-started' },
  { title: 'Subscriptions & connect', desc: 'Local bridge, CLI mode & distributed workers', href: '/docs/subscriptions-and-connect' },
  { title: 'Recipes & Q&A', desc: 'Simple to multi-friend setups & FAQ', href: '/docs/recipes-and-qa' },
  { title: 'API & WebSocket', desc: 'REST endpoints, WS /ws & WS /ws/worker', href: '/docs/api-reference' },
  { title: 'Configuration', desc: 'Canonical SCULTA_GEN_* env vars', href: '/docs/configuration' },
  { title: 'AI Agents', desc: 'llms.txt, AGENTS.md & SKILL.md', href: '/docs/agents' },
];

export default function HomePage() {
  return (
    <main className="flex flex-1 flex-col">
      {/* Hero */}
      <section className="hero-grid relative overflow-hidden border-b border-fd-border">
        <div
          aria-hidden="true"
          className="pointer-events-none absolute inset-x-0 top-0 h-[420px] bg-[radial-gradient(ellipse_75%_55%_at_50%_-10%,color-mix(in_srgb,var(--color-fd-primary)_22%,transparent),transparent)]"
        />
        <div className="relative mx-auto flex max-w-6xl flex-col items-center px-6 pt-16 pb-14 text-center md:pt-24 md:pb-20">
          <div className="mb-6 inline-flex flex-wrap items-center justify-center gap-2 rounded-full border border-fd-border bg-fd-card/80 px-3.5 py-1.5 text-xs font-medium text-fd-muted-foreground shadow-sm backdrop-blur">
            <span className="inline-flex h-2 w-2 rounded-full bg-fd-primary" />
            <span className="text-fd-foreground">v0.21.0</span>
            <span>·</span>
            <span>sculta 0.6.0 + Blender PBR</span>
            <span>·</span>
            <span className="inline-flex items-center gap-1">
              <Cpu className="h-3.5 w-3.5" /> 100% CPU-only
            </span>
          </div>

          <h1 className="max-w-4xl text-4xl font-bold tracking-tight text-fd-foreground sm:text-5xl md:text-6xl">
            Turn one image into a{' '}
            <span className="bg-gradient-to-r from-fd-primary via-sky-400 to-teal-400 bg-clip-text text-transparent">
              rigged, game-ready 3D .glb
            </span>
          </h1>

          <p className="mt-5 max-w-2xl text-base leading-relaxed text-fd-muted-foreground sm:text-lg">
            Parametric Python CAD compiled with <code>sculta</code>, self-healing connectivity &amp; lint loops,
            headless Blender PBR renders, and Three.js rigging — powered by API keys, your local CLI subscription, or
            friends helping over <code>ngrok</code>.
          </p>

          <div className="mt-8 flex flex-wrap items-center justify-center gap-3">
            <Link
              href="/docs/getting-started"
              className="inline-flex items-center gap-2 rounded-lg bg-fd-primary px-5 py-2.5 text-sm font-semibold text-fd-primary-foreground shadow-sm transition hover:opacity-90"
            >
              Get Started
              <ArrowRight className="h-4 w-4" />
            </Link>
            <Link
              href="/docs/recipes-and-qa"
              className="inline-flex items-center gap-2 rounded-lg border border-fd-border bg-fd-card px-5 py-2.5 text-sm font-semibold text-fd-foreground transition hover:bg-fd-accent"
            >
              <BookOpen className="h-4 w-4" />
              Recipes &amp; Q&amp;A
            </Link>
            <a
              href={REPO_URL}
              target="_blank"
              rel="noreferrer"
              className="inline-flex items-center gap-1.5 rounded-lg px-3.5 py-2.5 text-sm font-medium text-fd-muted-foreground transition hover:text-fd-foreground"
            >
              GitHub
              <ExternalLink className="h-3.5 w-3.5" />
            </a>
            <a
              href={DOCKER_URL}
              target="_blank"
              rel="noreferrer"
              className="inline-flex items-center gap-1.5 rounded-lg px-3.5 py-2.5 text-sm font-medium text-fd-muted-foreground transition hover:text-fd-foreground"
            >
              Docker Hub
              <ExternalLink className="h-3.5 w-3.5" />
            </a>
          </div>

          {/* Demo showcase */}
          <div className="mt-12 w-full max-w-5xl overflow-hidden rounded-2xl border border-fd-border bg-fd-card shadow-2xl">
            <div className="flex items-center justify-between border-b border-fd-border bg-fd-secondary/60 px-4 py-2.5 text-xs text-fd-muted-foreground">
              <div className="flex items-center gap-1.5">
                <span className="h-2.5 w-2.5 rounded-full bg-rose-400/70" />
                <span className="h-2.5 w-2.5 rounded-full bg-amber-400/70" />
                <span className="h-2.5 w-2.5 rounded-full bg-emerald-400/70" />
              </div>
              <span className="font-mono">localhost:8000/dashboard — Three.js live rig preview</span>
              <span className="hidden sm:inline">WS /ws</span>
            </div>
            <img
              src={`${BASE_PATH}/images/dashboard-demo.gif`}
              alt="sculta-gen dashboard 3D preview: orbiting the excavator, opening the cab door, toggling headlights, and moving the boom, arm and bucket"
              className="block w-full"
            />
          </div>
        </div>
      </section>

      {/* Feature Highlights */}
      <section className="mx-auto w-full max-w-6xl px-6 py-16 md:py-20">
        <div className="grid gap-6 md:grid-cols-3">
          {features.map((f) => {
            const Icon = f.icon;
            return (
              <Link
                key={f.title}
                href={f.href}
                className="group flex flex-col justify-between rounded-2xl border border-fd-border bg-fd-card p-6 transition hover:border-fd-primary/50 hover:shadow-md"
              >
                <div>
                  <div className="mb-4 inline-flex h-10 w-10 items-center justify-center rounded-lg border border-fd-border bg-fd-secondary text-fd-primary">
                    <Icon className="h-5 w-5" />
                  </div>
                  <h2 className="text-lg font-semibold text-fd-foreground">{f.title}</h2>
                  <p className="mt-2 text-sm leading-relaxed text-fd-muted-foreground">{f.desc}</p>
                </div>
                <span className="mt-5 inline-flex items-center gap-1.5 text-sm font-medium text-fd-primary">
                  {f.label}
                  <ArrowRight className="h-3.5 w-3.5 transition group-hover:translate-x-0.5" />
                </span>
              </Link>
            );
          })}
        </div>
      </section>

      {/* 30-second Quickstart */}
      <section className="border-y border-fd-border bg-fd-secondary/30">
        <div className="mx-auto grid max-w-6xl items-center gap-10 px-6 py-16 md:grid-cols-5">
          <div className="md:col-span-2">
            <div className="mb-3 inline-flex items-center gap-1.5 rounded-full border border-fd-border bg-fd-card px-3 py-1 text-xs font-medium text-fd-primary">
              <Zap className="h-3.5 w-3.5" />
              30-second Quickstart
            </div>
            <h2 className="text-2xl font-bold tracking-tight text-fd-foreground sm:text-3xl">
              One container. Multi-arch. Zero GPU needed.
            </h2>
            <p className="mt-3 text-sm leading-relaxed text-fd-muted-foreground">
              Ships pre-built for <code>linux/amd64</code> and <code>linux/arm64</code> with <code>sculta 0.6.0</code>,
              headless Blender, FastAPI, and the Three.js dashboard. Open{' '}
              <code>http://localhost:8000/dashboard</code> right after start.
            </p>
            <div className="mt-5 flex flex-wrap gap-4 text-xs text-fd-muted-foreground">
              <span className="inline-flex items-center gap-1.5">
                <ShieldCheck className="h-4 w-4 text-fd-primary" />
                Sandboxed build.py
              </span>
              <span className="inline-flex items-center gap-1.5">
                <Terminal className="h-4 w-4 text-fd-primary" />
                codex · claude · agent
              </span>
            </div>
          </div>

          <div className="md:col-span-3">
            <div className="overflow-hidden rounded-xl border border-fd-border bg-fd-card shadow-sm">
              <div className="flex items-center justify-between border-b border-fd-border bg-fd-secondary/70 px-4 py-2 text-xs text-fd-muted-foreground">
                <span className="font-mono">bash</span>
                <span>Docker Hub · matrunchyk/sculta-gen:latest</span>
              </div>
              <pre className="overflow-x-auto p-5 text-xs leading-relaxed text-fd-foreground sm:text-sm">
                <code>{quickstartCmd}</code>
              </pre>
            </div>
            <p className="mt-3 text-xs text-fd-muted-foreground">
              Prefer zero API credits?{' '}
              <Link href="/docs/subscriptions-and-connect" className="font-medium text-fd-primary underline-offset-4 hover:underline">
                Run with your Codex or Claude Code subscription →
              </Link>
            </p>
          </div>
        </div>
      </section>

      {/* Docs Directory */}
      <section className="mx-auto w-full max-w-6xl px-6 py-16">
        <div className="mb-8 flex flex-col justify-between gap-4 sm:flex-row sm:items-end">
          <div>
            <h2 className="text-2xl font-bold tracking-tight text-fd-foreground">Explore the docs</h2>
            <p className="mt-1 text-sm text-fd-muted-foreground">
              Concise guides for humans and structured endpoints for AI agents.
            </p>
          </div>
          <a
            href={`${BASE_PATH}/llms.txt`}
            className="inline-flex items-center gap-1.5 rounded-md border border-fd-border bg-fd-card px-3 py-1.5 font-mono text-xs text-fd-foreground transition hover:border-fd-primary/50"
          >
            /llms.txt
            <ExternalLink className="h-3 w-3" />
          </a>
        </div>

        <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
          {links.map((item) => (
            <Link
              key={item.href}
              href={item.href}
              className="group rounded-xl border border-fd-border bg-fd-card p-5 transition hover:border-fd-primary/50"
            >
              <div className="flex items-center justify-between">
                <span className="font-semibold text-fd-foreground">{item.title}</span>
                <ArrowRight className="h-4 w-4 text-fd-muted-foreground transition group-hover:translate-x-0.5 group-hover:text-fd-primary" />
              </div>
              <p className="mt-1.5 text-sm text-fd-muted-foreground">{item.desc}</p>
            </Link>
          ))}
        </div>

        {/* Secondary visual strip */}
        <div className="mt-14 overflow-hidden rounded-2xl border border-fd-border bg-fd-card">
          <img
            src={`${BASE_PATH}/images/hero.png`}
            alt="Parametric CAD wireframe of an excavator transitioning into a polished PBR render"
            className="block w-full"
          />
        </div>
      </section>

      <footer className="mt-auto border-t border-fd-border bg-fd-secondary/20">
        <div className="mx-auto flex max-w-6xl flex-col items-center justify-between gap-3 px-6 py-8 text-xs text-fd-muted-foreground sm:flex-row">
          <span>
            MIT License · Built by{' '}
            <a href={REPO_URL} className="underline underline-offset-4 hover:text-fd-foreground">
              matrunchyk/sculta-gen
            </a>{' '}
            (bundles upstream sculta under MIT and Blender under GPL-3.0-or-later)
          </span>
          <div className="flex items-center gap-4">
            <Link href="/docs" className="hover:text-fd-foreground">Docs</Link>
            <Link href="/docs/recipes-and-qa" className="hover:text-fd-foreground">Q&amp;A</Link>
            <a href={`${BASE_PATH}/llms.txt`} className="hover:text-fd-foreground">llms.txt</a>
            <a href={DOCKER_URL} className="hover:text-fd-foreground">Docker Hub</a>
          </div>
        </div>
      </footer>
    </main>
  );
}
