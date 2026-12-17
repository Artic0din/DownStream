import { QueryClientProvider } from '@tanstack/react-query';
import {
  Outlet,
  RouterProvider,
  createHashHistory,
  createRootRoute,
  createRoute,
  createRouter,
} from '@tanstack/react-router';
import { StrictMode, useState } from 'react';
import { ROUTER_PRELOAD_STALE_TIME_MS, createAppQueryClient } from './query/client';

export { createAppQueryClient };

const rootRoute = createRootRoute({
  component: function RootShell() {
    return (
      <main>
        <h1>DownStream</h1>
        <Outlet />
      </main>
    );
  },
});

const indexRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/',
  component: () => null,
});

const routeTree = rootRoute.addChildren([indexRoute]);

export function createAppRouter() {
  return createRouter({
    routeTree,
    history: createHashHistory(),
    defaultPreload: 'intent',
    defaultPreloadStaleTime: ROUTER_PRELOAD_STALE_TIME_MS,
  });
}

export function App() {
  const [queryClient] = useState(createAppQueryClient);
  const [router] = useState(createAppRouter);

  return (
    <StrictMode>
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>
    </StrictMode>
  );
}
