import type { BaseLayoutProps } from 'fumadocs-ui/layouts/shared';

export const BASE_PATH = '/sculta-gen';
export const REPO_URL = 'https://github.com/matrunchyk/sculta-gen';
export const DOCKER_URL = 'https://hub.docker.com/r/matrunchyk/sculta-gen';

export function baseOptions(): BaseLayoutProps {
  return {
    nav: {
      title: (
        <span className="inline-flex items-center gap-2 font-semibold tracking-tight">
          <span className="inline-flex h-6 w-6 items-center justify-center rounded-md bg-fd-primary text-xs font-bold text-fd-primary-foreground shadow-sm">
            S
          </span>
          <span>sculta-gen</span>
        </span>
      ),
    },
    githubUrl: REPO_URL,
    links: [
      { text: 'Docs', url: '/docs', active: 'nested-url' },
      { text: 'Recipes & Q&A', url: '/docs/recipes-and-qa' },
      { text: 'API', url: '/docs/api-reference' },
      { text: 'llms.txt', url: `${BASE_PATH}/llms.txt`, external: true },
    ],
  };
}
