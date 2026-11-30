const apiPort = Number(process.env.DYNATSIMO_API_PORT || 8000);
const geoserverTarget = process.env.GEOSERVER_PROXY_TARGET || "https://data.madatlas.mg";

export default {
  server: {
    proxy: {
      "/api": {
        target: `http://127.0.0.1:${apiPort}`,
        changeOrigin: true,
      },
      "/geoserver": {
        target: geoserverTarget,
        changeOrigin: true,
        secure: true,
      },
    },
  },
};
