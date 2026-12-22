"""stack/extensions/bank_allowlist.py against the pinned Hindsight release.

Two layers:
- coverage (always runs, standard library only): every ``BankWriteOperation`` member
  in the pinned submodule source is classified by ``WRITE_OPERATION_POLICY``;
- behaviour (needs ``hindsight_api`` importable at the pinned version, e.g. a venv
  with ``hindsight-api-slim`` at the pinned version; skipped visibly otherwise): the validator's
  verdicts on the real upstream context classes.
"""
import ast
import asyncio
import importlib
import importlib.metadata
import importlib.util
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
UPSTREAM_VALIDATOR = ROOT / "hindsight/hindsight-api-slim/hindsight_api/extensions/operation_validator.py"
ALLOWLIST = ROOT / "stack/extensions/bank_allowlist.py"


def upstream_write_operations(enum="BankWriteOperation"):
    tree = ast.parse(UPSTREAM_VALIDATOR.read_text())
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == enum:
            return {t.id for stmt in node.body if isinstance(stmt, ast.Assign) for t in stmt.targets}
    raise AssertionError(f"{enum} not found in the pinned submodule")


def classified_operations(table="WRITE_OPERATION_POLICY"):
    tree = ast.parse(ALLOWLIST.read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == table for t in node.targets):
            table_ = node.value.body if isinstance(node.value, ast.IfExp) else node.value  # `{...} if loaded else {}`
            return {key.attr for key in table_.keys}
    raise AssertionError(f"{table} not found")


class CoverageTest(unittest.TestCase):
    def test_every_pinned_write_operation_is_classified(self):
        for enum, table in (("BankWriteOperation", "WRITE_OPERATION_POLICY"),
                            ("KnowledgeBankWriteOperation", "KNOWLEDGE_WRITE_POLICY")):
            with self.subTest(enum=enum):
                upstream = upstream_write_operations(enum)
                classified = classified_operations(table)
                self.assertEqual(sorted(upstream - classified), [], f"operations missing from {table}")
                self.assertEqual(sorted(classified - upstream), [], "operations not in the pinned release")


class PreviousReleaseTest(unittest.TestCase):
    """The extension is mounted from the repo, so the engine `upgrade` rolls back to (v1.1.0, no knowledge banks,
    still with MERGE_BANK_MISSION) loads this same file: found in the SYN-34 live run, where it failed to import."""

    def load_against_previous_release(self):
        import enum
        import types
        names = ("BankWriteContext", "ConsolidateContext", "CreateBankContext", "ImportContext", "MemoryUpdateContext",
                 "MentalModelRefreshContext", "RecallContext", "ReflectContext", "RetainContext")
        members = sorted(upstream_write_operations() | {"MERGE_BANK_MISSION"})
        validator = types.ModuleType("hindsight_api.extensions.operation_validator")
        validator.__dict__.update({n: type(n, (), {}) for n in names})
        validator.BankWriteOperation = enum.StrEnum("BankWriteOperation", {m: m.lower() for m in members})

        class ValidationResult:
            def __init__(self, allowed):
                self.allowed = allowed

            @classmethod
            def accept(cls):
                return cls(True)

            @classmethod
            def reject(cls, reason):
                return cls(False)

        class OperationValidatorExtension:
            def __init__(self, config):
                self.config = config
        validator.ValidationResult, validator.OperationValidatorExtension = ValidationResult, OperationValidatorExtension
        stand_ins = {"hindsight_api": types.ModuleType("hindsight_api"),
                     "hindsight_api.extensions": types.ModuleType("hindsight_api.extensions"),
                     "hindsight_api.extensions.operation_validator": validator}
        spec = importlib.util.spec_from_file_location("bank_allowlist_previous", ALLOWLIST)
        module = importlib.util.module_from_spec(spec)
        saved = {k: sys.modules.get(k) for k in stand_ins}
        sys.modules.update(stand_ins)
        try:
            spec.loader.exec_module(module)
        finally:
            for key, value in saved.items():
                if value is None:
                    sys.modules.pop(key, None)
                else:
                    sys.modules[key] = value
        return module, validator

    def test_it_loads_and_classifies_the_previous_releases_writes(self):
        module, validator = self.load_against_previous_release()
        self.assertEqual(module.KNOWLEDGE_WRITE_POLICY, {})  # no knowledge banks before v1.3.0
        merge = validator.BankWriteOperation.MERGE_BANK_MISSION
        self.assertEqual(module.WRITE_OPERATION_POLICY[merge], module.WRITE)
        v = module.BankAllowlistValidator({"allowed_banks": "alpha"})
        for bank, allowed in (("alpha", True), ("other", False)):
            ctx = SimpleNamespace(bank_id=bank, operation=merge)
            self.assertEqual(asyncio.run(v.validate_bank_write(ctx)).allowed, allowed)


def pinned_engine_version():
    for line in (ROOT / "hindsight/hindsight-api-slim/pyproject.toml").read_text().splitlines():
        if line.startswith("version"):
            return line.split("=", 1)[1].strip().strip('"')
    raise AssertionError("no version in the pinned submodule's pyproject.toml")


def load_validator_module():
    pinned = pinned_engine_version()
    try:
        importlib.import_module("hindsight_api.extensions.operation_validator")
    except ImportError as e:
        raise unittest.SkipTest(f"hindsight_api not importable ({e}); behaviour tests need hindsight-api-slim {pinned}")
    installed = importlib.metadata.version("hindsight-api-slim")
    if installed != pinned:
        raise unittest.SkipTest(f"hindsight-api-slim {installed} installed, pinned release is {pinned}")
    sys.path.insert(0, str(ALLOWLIST.parent))
    try:
        return importlib.import_module("bank_allowlist")
    finally:
        sys.path.remove(str(ALLOWLIST.parent))


class BehaviourTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_validator_module()
        cls.ov = importlib.import_module("hindsight_api.extensions.operation_validator")
        cls.models = importlib.import_module("hindsight_api.models")

    def validator(self, banks="alpha, beta"):
        return self.mod.BankAllowlistValidator({"allowed_banks": banks})

    def run_hook(self, coro):
        return asyncio.run(coro)

    def rc(self):
        return self.models.RequestContext(api_key="k")

    def write(self, v, bank, op):
        return self.run_hook(v.validate_bank_write(self.ov.BankWriteContext(bank_id=bank, operation=op, request_context=self.rc())))

    def test_parse_trims_and_deduplicates(self):
        self.assertEqual(self.mod.parse_allowed_banks(" alpha,beta,,alpha "), ["alpha", "beta"])

    def test_create_bank(self):
        v = self.validator()
        ok = self.run_hook(v.validate_create_bank(self.ov.CreateBankContext(bank_id="alpha", request_context=self.rc())))
        no = self.run_hook(v.validate_create_bank(self.ov.CreateBankContext(bank_id="gamma", request_context=self.rc())))
        self.assertTrue(ok.allowed)
        self.assertFalse(no.allowed)
        self.assertEqual(no.status_code, 403)
        self.assertIn("gamma", no.reason)
        self.assertIn("alpha, beta", no.reason)

    def test_refusal_is_logged_with_the_remedy_and_no_content(self):
        v = self.validator()
        ctx = self.ov.RetainContext(bank_id="gamma", contents=[{"content": "private text"}], request_context=self.rc())
        with self.assertLogs("bank_allowlist", level="WARNING") as logs:
            result = self.run_hook(v.validate_retain(ctx))
        self.assertIn("synedara configure --bank gamma", result.reason)
        self.assertEqual(len(logs.records), 1)
        message = logs.records[0].getMessage()
        self.assertEqual(logs.records[0].levelname, "WARNING")
        for part in ("retain", "'gamma'", "alpha, beta"):
            self.assertIn(part, message)
        self.assertNotIn("private text", message)
        with self.assertLogs("bank_allowlist", level="WARNING") as logs:
            self.write(v, "gamma", self.ov.BankWriteOperation.CREATE_DIRECTIVE)
        self.assertIn("create_directive", logs.records[0].getMessage())
        with self.assertNoLogs("bank_allowlist", level="WARNING"):
            self.run_hook(v.validate_retain(self.ov.RetainContext(bank_id="alpha", contents=[], request_context=self.rc())))

    def test_retain(self):
        v = self.validator()
        ctx = lambda b: self.ov.RetainContext(bank_id=b, contents=[{"content": "x"}], request_context=self.rc())
        self.assertTrue(self.run_hook(v.validate_retain(ctx("beta"))).allowed)
        self.assertFalse(self.run_hook(v.validate_retain(ctx("gamma"))).allowed)

    def test_writes_only_on_listed_banks(self):
        v = self.validator()
        for op, policy in self.mod.WRITE_OPERATION_POLICY.items():
            if policy != self.mod.WRITE:
                continue
            with self.subTest(op=op):
                self.assertTrue(self.write(v, "alpha", op).allowed)
                self.assertFalse(self.write(v, "gamma", op).allowed)

    def test_deletes_open_on_every_bank(self):
        v = self.validator()
        deletes = [op for op, p in self.mod.WRITE_OPERATION_POLICY.items() if p == self.mod.DELETE]
        self.assertIn(self.ov.BankWriteOperation.DELETE_BANK, deletes)
        for op in deletes:
            with self.subTest(op=op):
                self.assertTrue(self.write(v, "gamma", op).allowed)

    def test_alias_operations_follow_the_owning_bank(self):
        v = self.validator()
        self.assertFalse(self.write(v, "gamma", self.ov.BankWriteOperation.CREATE_BANK_ALIAS).allowed)
        self.assertTrue(self.write(v, "alpha", self.ov.BankWriteOperation.CREATE_BANK_ALIAS).allowed)

    def test_unknown_operation_refused(self):
        v = self.validator()
        with self.assertLogs("bank_allowlist", level="WARNING") as logs:
            result = self.write(v, "alpha", "some_future_write")
        self.assertFalse(result.allowed)
        self.assertIn("unknown", result.reason)
        # every refusal names the bank, the operation and the configured banks (guide 6.3)
        for part in ("some_future_write", "'alpha'", "configured banks: alpha, beta"):
            self.assertIn(part, logs.records[0].getMessage())

    def test_curation_refresh_consolidation(self):
        v = self.validator()
        hooks = [
            lambda b: v.validate_memory_update(self.ov.MemoryUpdateContext(bank_id=b, memory_id="m", request_context=self.rc())),
            lambda b: v.validate_mental_model_refresh(
                self.ov.MentalModelRefreshContext(bank_id=b, mental_model_id=None, request_context=self.rc())
            ),
            lambda b: v.validate_consolidate(self.ov.ConsolidateContext(bank_id=b, request_context=self.rc())),
        ]
        for hook in hooks:
            self.assertTrue(self.run_hook(hook("alpha")).allowed)
            self.assertFalse(self.run_hook(hook("gamma")).allowed)

    def test_archive_import_only_into_listed_banks(self):
        v = self.validator()
        ctx = lambda b: self.ov.ImportContext(bank_id=b, request_context=self.rc(), documents=[])
        self.assertTrue(self.run_hook(v.validate_import(ctx("alpha"))).allowed)
        refused = self.run_hook(v.validate_import(ctx("gamma")))
        self.assertFalse(refused.allowed)
        self.assertIn("importing into it is refused", refused.reason)

    def kb_write(self, v, bank, op):
        return self.run_hook(v.validate_knowledge_bank_write(
            self.ov.KnowledgeBankWriteContext(bank_id=bank, operation=op, request_context=self.rc())))

    def test_knowledge_banks_follow_the_same_list(self):
        """A knowledge bank (v1.3.0) is created and written only when listed; its deletes stay open; an
        unknown knowledge-bank write is refused. Upstream's own hooks accept everything."""
        v = self.validator()
        create = lambda b: self.run_hook(v.validate_create_knowledge_bank(
            self.ov.CreateKnowledgeBankContext(bank_id=b, request_context=self.rc())))
        self.assertTrue(create("alpha").allowed)
        refused = create("gamma")
        self.assertFalse(refused.allowed)
        self.assertEqual(refused.status_code, 403)
        self.assertIn("synedara configure --bank gamma", refused.reason)
        for op, policy in self.mod.KNOWLEDGE_WRITE_POLICY.items():
            with self.subTest(op=op):
                self.assertTrue(self.kb_write(v, "alpha", op).allowed)
                self.assertEqual(self.kb_write(v, "gamma", op).allowed, policy == self.mod.DELETE)
        self.assertIn(self.ov.KnowledgeBankWriteOperation.INGEST_KNOWLEDGE_BANK,
                      [op for op, p in self.mod.KNOWLEDGE_WRITE_POLICY.items() if p == self.mod.WRITE])
        with self.assertLogs("bank_allowlist", level="WARNING"):
            self.assertFalse(self.kb_write(v, "alpha", "some_future_kb_write").allowed)

    def test_reads_left_to_upstream_default(self):
        v = self.validator()
        self.assertIs(type(v).validate_bank_read, self.ov.OperationValidatorExtension.validate_bank_read)
        self.assertIs(type(v).filter_mcp_tools, self.ov.OperationValidatorExtension.filter_mcp_tools)
        self.assertIs(type(v).validate_knowledge_bank_read, self.ov.OperationValidatorExtension.validate_knowledge_bank_read)

    def test_empty_list_fails_open(self):
        v = self.validator("")
        self.assertTrue(self.run_hook(v.validate_create_bank(self.ov.CreateBankContext(bank_id="any", request_context=self.rc()))).allowed)
        self.assertTrue(self.write(v, "any", self.ov.BankWriteOperation.UPDATE_BANK).allowed)

    def test_loader_resolves_the_documented_path(self):
        """The engine's own loader, with the environment stack/compose.yaml sets."""
        from unittest import mock
        loader = importlib.import_module("hindsight_api.extensions.loader")
        env = {"HINDSIGHT_API_OPERATION_VALIDATOR_EXTENSION": "bank_allowlist:BankAllowlistValidator",
               "HINDSIGHT_API_OPERATION_VALIDATOR_ALLOWED_BANKS": "alpha,beta"}
        sys.path.insert(0, str(ALLOWLIST.parent))
        try:
            with mock.patch.dict("os.environ", env):
                extension = loader.load_extension("OPERATION_VALIDATOR", self.ov.OperationValidatorExtension)
        finally:
            sys.path.remove(str(ALLOWLIST.parent))
        self.assertEqual(type(extension).__name__, "BankAllowlistValidator")
        self.assertEqual(extension.allowed, ["alpha", "beta"])


if __name__ == "__main__":
    unittest.main()
