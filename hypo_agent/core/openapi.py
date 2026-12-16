from hypo_agent.schema import Error, HTTP_STATUS


def install_openapi(app):
    original = app.openapi

    def openapi():
        if app.openapi_schema is not None:
            return app.openapi_schema
        document = original()
        components = document.setdefault("components", {})
        components.setdefault("securitySchemes", {})["BearerAuth"] = {"type": "http", "scheme": "bearer"}
        document["security"] = [{"BearerAuth": []}]
        components.setdefault("schemas", {})["Error"] = Error.model_json_schema()
        for path in document["paths"].values():
            for operation in path.values():
                if not isinstance(operation, dict) or "responses" not in operation:
                    continue
                operation["responses"].pop("422", None)
                for status in HTTP_STATUS.values():
                    operation["responses"][str(status)] = {"description": "统一错误",
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}}
        traces = document.get("paths", {}).get("/v1/console/traces", {}).get("get")
        if traces is not None:
            parameters = traces.setdefault("parameters", [])
            if not any(p.get("name") == "result" for p in parameters):
                parameters.append({"name": "result", "in": "query", "required": False,
                    "description": "按批次级结果筛选；与流水账 outcome 筛选并存，由控制台实现",
                    "schema": {"$ref": "#/components/schemas/TraceResult"}})
            if not any(p.get("name") == "module" for p in parameters):
                parameters.append({"name": "module", "in": "query", "required": False,
                    "description": "只返回流水账里出现过该模块编号的批次，由控制台实现",
                    "schema": {"type": "string"}})
        app.openapi_schema = document
        return document

    app.openapi = openapi
