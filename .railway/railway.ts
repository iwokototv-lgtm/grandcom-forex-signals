import { defineRailway, github, project, service } from "railway/iac";

export const partial = "gold-signals-production";

export default defineRailway(() => {
  const gold = service("gold-signals-production", {
    source: github("iwokototv-lgtm/grandcom-forex-signals", {
      branch: "main",
      checkSuites: false,
      rootDirectory: "backend",
    }),
    build: {
      buildEnvironment: "V3",
      builder: "DOCKERFILE",
      dockerfilePath: "Dockerfile",
    },
    start: "python -m uvicorn gold_server_v3:app --host 0.0.0.0 --port 8000 --log-level info",
    deploy: {
      restartPolicyType: "NEVER",
    },
    replicas: { "us-west2": 1 },
  });

  return project("serene-magic", {
    variables: { managed: false },
    resources: [gold],
  });
});
