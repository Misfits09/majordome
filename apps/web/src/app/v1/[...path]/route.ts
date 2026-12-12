import { proxyToBackend } from "@/lib/backend-proxy";

export const dynamic = "force-dynamic";

export {
  proxyToBackend as GET,
  proxyToBackend as HEAD,
  proxyToBackend as POST,
  proxyToBackend as PUT,
  proxyToBackend as PATCH,
  proxyToBackend as DELETE,
  proxyToBackend as OPTIONS,
};
