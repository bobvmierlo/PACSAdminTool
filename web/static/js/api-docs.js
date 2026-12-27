// api-docs.js — starts the API documentation (/api/docs).
SwaggerUIBundle({
  url: "/static/openapi.yaml",
  dom_id: "#swagger-ui",
  presets: [SwaggerUIBundle.presets.apis],
  layout: "BaseLayout",
  validatorUrl: null,          // never send anything to swagger.io
});
