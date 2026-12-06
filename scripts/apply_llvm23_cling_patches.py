#!/usr/bin/env python3
"""Apply LLVM 23.1.6 / Cling compatibility edits.

Run from any directory; the script locates the repository relative to this
file and expects cloned ``llvm-project/`` and ``cling/`` source trees there.
The transformations intentionally fail when expected source anchors change,
rather than silently producing a partially patched source tree.
"""

import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LLVM_REPO = ROOT / "llvm-project"
CLING_REPO = ROOT / "cling"


def run_checked(command: list[str], *, cwd: Path | None = None) -> None:
    print("+", " ".join(command), flush=True)
    subprocess.run(command, cwd=cwd, check=True)


def apply_cling_pch_guard() -> None:
    """Disable PCH reuse for Cling libraries and executables."""
    cmake_file = CLING_REPO / "CMakeLists.txt"
    content = cmake_file.read_text(encoding="utf-8")
    replacements = (
        (
            "llvm_add_library(${name} ${ARG_ENABLE_SHARED} DISABLE_LLVM_LINK_LLVM_DYLIB",
            "llvm_add_library(${name} ${ARG_ENABLE_SHARED} DISABLE_LLVM_LINK_LLVM_DYLIB DISABLE_PCH_REUSE",
        ),
        (
            "add_llvm_executable( ${name} ${ARGN} )",
            "add_llvm_executable( ${name} DISABLE_PCH_REUSE ${ARGN} )",
        ),
    )

    changed = False
    for old, new in replacements:
        old_count = content.count(old)
        new_count = content.count(new)
        # For the library anchor, ``new`` contains ``old`` as a prefix;
        # for the executable anchor it does not. Accept either representation
        # as already patched, but reject duplicate or ambiguous occurrences.
        if new_count == 1 and old_count in (0, 1):
            continue
        if new_count == 0 and old_count == 1:
            content = content.replace(old, new, 1)
            changed = True
            continue
        raise SystemExit(
            "Cling PCH reuse guard: expected exactly one unapplied or "
            f"already-applied CMake anchor in {cmake_file}; "
            f"found old={old_count}, new={new_count}: {old!r}"
        )

    if changed:
        cmake_file.write_text(content, encoding="utf-8")
        print("Cling PCH reuse guard: patched")
    else:
        print("Cling PCH reuse guard: already present")


if not LLVM_REPO.is_dir() or not CLING_REPO.is_dir():
    raise SystemExit(
        "Expected llvm-project/ and cling/ directories next to the scripts/ folder. "
        "Run this script after cloning both repositories."
    )

# Generated PCH guard, then the LLVM 23.1.6 / Cling compatibility edits.
os.chdir(ROOT)
apply_cling_pch_guard()


def replace_exactly_once(path: Path, old: str, new: str, label: str) -> None:
    content = path.read_text(encoding="utf-8")
    if new in content:
        print(f"{label}: already patched")
        return
    count = content.count(old)
    if count != 1:
        raise SystemExit(
            f"{label}: expected exactly one patch anchor in {path}, found {count}"
        )
    path.write_text(content.replace(old, new, 1), encoding="utf-8")
    print(f"{label}: patched {path}")

# Clang 23 stores the anonymous-tag printing mode in
# PrintingPolicy::AnonymousTagNameStyle (an unsigned bitfield).
ast_cpp = Path("cling/lib/Utils/AST.cpp")
replace_exactly_once(
    ast_cpp,
    "Policy.AnonymousTagLocations = false;",
    "Policy.AnonymousTagNameStyle = static_cast<unsigned>(\n"
    "        clang::PrintingPolicy::AnonymousTagMode::Plain);",
    "Cling AST.cpp / Clang 23 PrintingPolicy compatibility",
)

# LLVM 23.1.6 removed the pipeline-level Os/Oz optimization levels.
# Upstream maps both size modes to O2; size preference is represented
# by the optsize/minsize function attributes instead.
backend_cpp = Path("cling/lib/Interpreter/BackendPasses.cpp")
backend_content = backend_cpp.read_text(encoding="utf-8")
old_size_levels = (
    "OptimizationLevel::Os",
    "OptimizationLevel::Oz",
)
size_level_counts = [backend_content.count(token) for token in old_size_levels]
if size_level_counts == [0, 0]:
    print("Cling BackendPasses.cpp / LLVM 23 OptimizationLevel compatibility: already patched")
elif size_level_counts == [1, 1]:
    for token in old_size_levels:
        backend_content = backend_content.replace(
            token, "OptimizationLevel::O2", 1
        )
    backend_cpp.write_text(backend_content, encoding="utf-8")
    print("Cling BackendPasses.cpp / LLVM 23 OptimizationLevel compatibility: patched")
else:
    raise SystemExit(
        "Cling BackendPasses.cpp / LLVM 23 OptimizationLevel compatibility: "
        f"expected one Os and one Oz reference, found {size_level_counts}"
    )

# Grant ParserStateRAII access to clang::Parser's saved parser state.
parser_h = Path("llvm-project/clang/include/clang/Parse/Parser.h")
parser = parser_h.read_text(encoding="utf-8")

if "class ParserStateRAII;" not in parser:
    namespace_marker = "namespace clang {"
    namespace_pos = parser.find(namespace_marker)
    if namespace_pos < 0:
        raise SystemExit(
            f"Could not find namespace clang declaration in {parser_h}"
        )
    forward_decl = (
        "namespace cling {\n"
        "class ParserStateRAII;\n"
        "}\n\n"
    )
    parser = parser[:namespace_pos] + forward_decl + parser[namespace_pos:]

friend_decl = "  friend class ::cling::ParserStateRAII;\n"
if friend_decl.strip() not in parser:
    class_marker = "class Parser : public CodeCompletionHandler {"
    class_pos = parser.find(class_marker)
    if class_pos < 0:
        raise SystemExit(
            f"Could not find clang::Parser class declaration in {parser_h}"
        )
    public_marker = "\npublic:\n"
    public_pos = parser.find(public_marker, class_pos)
    if public_pos < 0:
        raise SystemExit(
            f"Could not find public section in clang::Parser in {parser_h}"
        )
    insert_at = public_pos + len(public_marker)
    parser = parser[:insert_at] + friend_decl + parser[insert_at:]

parser_h.write_text(parser, encoding="utf-8")
print("Clang Parser.h: ensured ParserStateRAII forward declaration and friendship")

# Cling 8067e88 expects three RAII helpers that are not part of the
# upstream LLVM 23.1.6 Clang headers. Restore compatible definitions.
def insert_before_once(path: Path, marker: str, insertion: str,
                       already: str, label: str) -> None:
    content = path.read_text(encoding="utf-8")
    if already in content:
        print(f"{label}: already patched")
        return
    count = content.count(marker)
    if count != 1:
        raise SystemExit(
            f"{label}: expected exactly one insertion anchor in {path}, found {count}"
        )
    path.write_text(content.replace(marker, insertion + marker, 1),
                    encoding="utf-8")
    print(f"{label}: patched {path}")

# Parser::ParserCurTokRestoreRAII: save and restore the current token.
parser_h = Path("llvm-project/clang/include/clang/Parse/Parser.h")
insert_before_once(
    parser_h,
    "  Scope *getCurScope() const { return Actions.getCurScope(); }",
    """  /// Save and restore the parser's current token (required by Cling).
class ParserCurTokRestoreRAII {
private:
  Parser &P;
  Token SavedTok;
public:
  explicit ParserCurTokRestoreRAII(Parser &P) : P(P), SavedTok(P.Tok) {}
  void pop() {
    if (SavedTok.is(tok::unknown))
      return;
    P.Tok = SavedTok;
    SavedTok.startToken();
  }
  ~ParserCurTokRestoreRAII() { pop(); }
};

""",
    "class ParserCurTokRestoreRAII",
    "Clang Parser current-token RAII compatibility",
)

# Preprocessor::CleanupAndRestoreCacheRAII: isolate token/lexer state
# while Cling loads a library, then restore the caller's full state.
pp_h = Path("llvm-project/clang/include/clang/Lex/Preprocessor.h")
insert_before_once(
    pp_h,
    "  /// Pop the current lexer/macro exp off the top of the lexer stack.",
    """  /// Save and restore the preprocessor state used by Cling's #pragma load.
class CleanupAndRestoreCacheRAII {
private:
  Preprocessor &PP;
  CachedTokensTy SavedCachedTokens;
  CachedTokensTy::size_type SavedCachedLexPos;
  std::vector<CachedTokensTy::size_type> SavedBacktrackPositions;
  std::vector<std::pair<CachedTokensTy, CachedTokensTy::size_type>>
      SavedUnannotatedBacktrackTokens;
  std::vector<IncludeStackInfo> SavedStack;
  llvm::SmallVector<std::unique_ptr<Lexer>, 2> SavedPendingDestroyLexers;
  Lexer *SavedCurLexer;
  PreprocessorLexer *SavedCurPPLexer;
  TokenLexer *SavedCurTokenLexer;
  ConstSearchDirIterator SavedCurDirLookup;
  Module *SavedCurLexerSubmodule;
  LexerCallback SavedCurLexerCallback;
  unsigned SavedLexLevel;
public:
  explicit CleanupAndRestoreCacheRAII(Preprocessor &PP)
      : PP(PP), SavedCachedTokens(std::move(PP.CachedTokens)),
        SavedCachedLexPos(PP.CachedLexPos),
        SavedBacktrackPositions(std::move(PP.BacktrackPositions)),
        SavedUnannotatedBacktrackTokens(
            std::move(PP.UnannotatedBacktrackTokens)),
        SavedStack(std::move(PP.IncludeMacroStack)),
        SavedPendingDestroyLexers(std::move(PP.PendingDestroyLexers)),
        SavedCurLexer(PP.CurLexer.release()),
        SavedCurPPLexer(PP.CurPPLexer),
        SavedCurTokenLexer(PP.CurTokenLexer.release()),
        SavedCurDirLookup(PP.CurDirLookup),
        SavedCurLexerSubmodule(PP.CurLexerSubmodule),
        SavedCurLexerCallback(PP.CurLexerCallback),
        SavedLexLevel(PP.LexLevel) {
    PP.CachedTokens.clear();
    PP.CachedLexPos = 0;
    PP.BacktrackPositions.clear();
    PP.UnannotatedBacktrackTokens.clear();
    PP.IncludeMacroStack.clear();
    PP.PendingDestroyLexers.clear();
    PP.CurLexer.reset(nullptr);
    PP.CurPPLexer = nullptr;
    PP.CurTokenLexer.reset(nullptr);
    PP.CurDirLookup = nullptr;
    PP.CurLexerSubmodule = nullptr;
    PP.CurLexerCallback = CLK_CachingLexer;
    PP.LexLevel = 0;
  }
  void pop() {
    if (SavedCurLexerCallback == nullptr)
      return;
    PP.CachedTokens = std::move(SavedCachedTokens);
    PP.CachedLexPos = SavedCachedLexPos;
    PP.BacktrackPositions = std::move(SavedBacktrackPositions);
    PP.UnannotatedBacktrackTokens =
        std::move(SavedUnannotatedBacktrackTokens);
    PP.IncludeMacroStack = std::move(SavedStack);
    PP.PendingDestroyLexers = std::move(SavedPendingDestroyLexers);
    PP.CurLexer.reset(SavedCurLexer);
    PP.CurPPLexer = SavedCurPPLexer;
    PP.CurTokenLexer.reset(SavedCurTokenLexer);
    PP.CurDirLookup = SavedCurDirLookup;
    PP.CurLexerSubmodule = SavedCurLexerSubmodule;
    PP.CurLexerCallback = SavedCurLexerCallback;
    PP.LexLevel = SavedLexLevel;
    SavedCachedTokens.clear();
    SavedCachedLexPos = 0;
    SavedBacktrackPositions.clear();
    SavedUnannotatedBacktrackTokens.clear();
    SavedStack.clear();
    SavedPendingDestroyLexers.clear();
    SavedCurLexer = nullptr;
    SavedCurPPLexer = nullptr;
    SavedCurTokenLexer = nullptr;
    SavedCurDirLookup = nullptr;
    SavedCurLexerSubmodule = nullptr;
    SavedCurLexerCallback = nullptr;
    SavedLexLevel = ~0U;
  }
  ~CleanupAndRestoreCacheRAII() { pop(); }
};

""",
    "class CleanupAndRestoreCacheRAII",
    "Clang Preprocessor cache-state RAII compatibility",
)

# Sema::ContextAndScopeRAII: preserve lexical context and scope when
# Cling executes the body of a #pragma load command.
sema_h = Path("llvm-project/clang/include/clang/Sema/Sema.h")
insert_before_once(
    sema_h,
    "  /// RAII object to handle the state changes required to synthesize",
    """  /// Save and restore both the declaration context and parser scope.
class ContextAndScopeRAII {
private:
  Sema &S;
  DeclContext *SavedContext;
  Scope *SavedScope;
  ProcessingContextState SavedContextState;
  QualType SavedCXXThisTypeOverride;
public:
  ContextAndScopeRAII(Sema &S, DeclContext *ContextToPush,
                      Scope *ScopeToPush)
      : S(S), SavedContext(S.CurContext), SavedScope(S.CurScope),
        SavedContextState(S.DelayedDiagnostics.pushUndelayed()),
        SavedCXXThisTypeOverride(S.CXXThisTypeOverride) {
    assert(ContextToPush && "pushing null context");
    S.CurContext = ContextToPush;
    S.CurScope = ScopeToPush;
  }
  void pop() {
    if (!SavedContext)
      return;
    S.CurContext = SavedContext;
    S.CurScope = SavedScope;
    S.DelayedDiagnostics.popUndelayed(SavedContextState);
    S.CXXThisTypeOverride = SavedCXXThisTypeOverride;
    SavedContext = nullptr;
    SavedScope = nullptr;
  }
  ~ContextAndScopeRAII() { pop(); }
};

""",
    "class ContextAndScopeRAII",
    "Clang Sema context/scope RAII compatibility",
)

# Clang 23 removed CodeGenerator::print(); Module::print() already
# emits the LLVM IR snapshot needed by Cling's state comparison.
cling_internal_state = Path("cling/lib/Interpreter/ClangInternalState.cpp")
replace_exactly_once(
    cling_internal_state,
    "    CG.print(Out);",
    "    (void)CG; // CodeGenerator::print() was removed in LLVM 23.",
    "Cling ClangInternalState / CodeGenerator compatibility",
)

# Reimplement printMacros() through the public macro table and
# MacroInfo token APIs available in Clang 23.
old_macro_dump = """    stdstrstream contentsOS;
    PP.printMacros(contentsOS);
    Out << "Ordered Alphabetically:\\n";
    std::vector<std::string> elems;
    {
      // Split the string into lines.
      char delim = '\\n';
      std::stringstream ss(contentsOS.str());
      std::string item;
      while (std::getline(ss, item, delim)) {
        elems.push_back(item);
      }
      // Sort them alphabetically
      std::sort(elems.begin(), elems.end());
    }
    for(std::vector<std::string>::iterator I = elems.begin(),
          E = elems.end(); I != E; ++I)
      Out << *I << '\\n';
    Out.flush();"""
new_macro_dump = """    Out << "Ordered Alphabetically:\\n";
    std::vector<std::string> elems;
    for (const auto &Entry : PP.macros()) {
      const clang::IdentifierInfo *II = Entry.first;
      if (!II)
        continue;
      const clang::MacroInfo *MI = PP.getMacroInfo(II);
      if (!MI)
        continue;
      std::string item = "#define " + II->getName().str();
      if (MI->isFunctionLike()) {
        item += "(";
        const auto Params = MI->params();
        unsigned NumParams = Params.size();
        unsigned NumNamedParams = NumParams;
        if (MI->isVariadic() && NumNamedParams > 0)
          --NumNamedParams;
        for (unsigned I = 0; I < NumNamedParams; ++I) {
          if (I)
            item += ", ";
          item += Params[I]->getName().str();
        }
        if (MI->isC99Varargs()) {
          if (NumNamedParams)
            item += ", ";
          item += "...";
        } else if (MI->isGNUVarargs()) {
          if (NumNamedParams)
            item += ", ";
          if (NumParams)
            item += Params[NumParams - 1]->getName().str();
          item += "...";
        }
        item += ")";
      }
      for (const clang::Token &Tok : MI->tokens()) {
        item += " ";
        item += PP.getSpelling(Tok);
      }
      elems.emplace_back(std::move(item));
    }
    std::sort(elems.begin(), elems.end());
    for (const std::string &item : elems)
      Out << item << '\\n';
    Out.flush();"""
replace_exactly_once(
    cling_internal_state,
    old_macro_dump,
    new_macro_dump,
    "Cling ClangInternalState / Preprocessor macro dump compatibility",
)

# Clang 23 exposes ShowColors through a typed accessor, not a public
# bitfield. Diagnostic option dumping also casts enum-class values.
ci_factory = Path("cling/lib/Interpreter/CIFactory.cpp")
replace_exactly_once(
    ci_factory,
    '          Out.indent(4) << #Name << ": " << DiagOpts.get##Name() << "\\n";',
    '          Out.indent(4) << #Name << ": " << static_cast<unsigned>(DiagOpts.get##Name()) << "\\n";',
    "Cling CIFactory / diagnostic enum output compatibility",
)
replace_exactly_once(
    ci_factory,
    "      CI->getDiagnosticOpts().ShowColors =\n"
    "        llvm::sys::Process::StandardOutIsDisplayed() ||\n"
    "        llvm::sys::Process::StandardErrIsDisplayed();",
    "      CI->getDiagnosticOpts().setShowColors(\n"
    "          (llvm::sys::Process::StandardOutIsDisplayed() ||\n"
    "           llvm::sys::Process::StandardErrIsDisplayed())\n"
    "              ? clang::ShowColorsKind::On\n"
    "              : clang::ShowColorsKind::Off);",
    "Cling CIFactory / ShowColors accessor compatibility",
)
replace_exactly_once(
    ci_factory,
    "PP.getHeaderSearchInfo().parseAndLoadModuleMapFile(*File, /*IsSystem*/ false);",
    "PP.getHeaderSearchInfo().parseAndLoadModuleMapFile(\n"
    "          *File, /*IsSystem*/ false, /*ImplicitlyDiscovered*/ false);",
    "Cling CIFactory / HeaderSearch module-map signature compatibility",
)

# LookupHelper.cpp contains a second use of the PrintingPolicy field
# removed by Clang 23. Keep the same anonymous-tag printing behavior.
lookup_helper = Path("cling/lib/Interpreter/LookupHelper.cpp")
replace_exactly_once(
    lookup_helper,
    "Policy.AnonymousTagLocations = false;",
    "Policy.AnonymousTagNameStyle = static_cast<unsigned>(\n"
    "          clang::PrintingPolicy::AnonymousTagMode::Plain);",
    "Cling LookupHelper / Clang 23 PrintingPolicy compatibility",
)

# Clang 23 removed Preprocessor::printMacro(). Reproduce Clang 23's
# PrintMacroDefinition formatting here so transaction diagnostics
# continue to print both #define and #undef directives.
transaction_cpp = Path("cling/lib/Interpreter/Transaction.cpp")
replace_exactly_once(
    transaction_cpp,
    "    PP.printMacro(this->m_II, this->m_MD, Out);",
    """    if (!this->m_II || !this->m_MD)
          return;

      if (this->m_MD->getKind() == clang::MacroDirective::MD_Undefine) {
        Out << "#undef " << this->m_II->getName();
        return;
      }

      const clang::MacroInfo *MI = this->m_MD->getMacroInfo();
      if (!MI)
        return;

      Out << "#define " << this->m_II->getName();
      if (MI->isFunctionLike()) {
        Out << '(';
        const auto Params = MI->params();
        for (unsigned I = 0; I < Params.size(); ++I) {
          if (I)
            Out << ", ";
          if (MI->isC99Varargs() && I + 1 == Params.size())
            Out << "...";
          else
            Out << Params[I]->getName();
        }
        if (MI->isGNUVarargs())
          Out << "...";
        Out << ')';
      }

      if (MI->tokens_empty() ||
          !MI->tokens_begin()->hasLeadingSpace())
        Out << ' ';
      for (const clang::Token &Tok : MI->tokens()) {
        if (Tok.hasLeadingSpace())
          Out << ' ';
        Out << PP.getSpelling(Tok);
      }""",
    "Cling Transaction / Clang 23 macro printing compatibility",
)

# LLVM/Clang 23 exposes the macro table through Preprocessor::macros();
# the old macro_begin()/macro_end() accessors are unavailable there.
# Update both Display.cpp loops while preserving their iterator logic.
display_cpp = Path("cling/lib/MetaProcessor/Display.cpp")
display_content = display_cpp.read_text(encoding="utf-8")
old_macro_typedef = "  typedef Preprocessor::macro_iterator macro_iterator;\n"
old_macro_loop = (
    "  for (macro_iterator macro = pp.macro_begin(); "
    "macro != pp.macro_end(); ++macro) {\n"
)
new_macro_loop = (
    "  const auto macro_range = pp.macros();\n"
    "  for (auto macro = macro_range.begin(); "
    "macro != macro_range.end(); ++macro) {\n"
)
old_typedef_count = display_content.count(old_macro_typedef)
old_loop_count = display_content.count(old_macro_loop)
new_loop_count = display_content.count(new_macro_loop)

if old_loop_count == 2 and old_typedef_count == 2:
    display_content = display_content.replace(old_macro_loop, new_macro_loop)
    display_content = display_content.replace(old_macro_typedef, "")
    display_cpp.write_text(display_content, encoding="utf-8")
    print("Cling Display.cpp / LLVM 23 macro iteration: patched (2 loops)")
elif (
    old_loop_count == 0
    and old_typedef_count == 0
    and new_loop_count == 2
    and "pp.macro_begin()" not in display_content
    and "pp.macro_end()" not in display_content
):
    print("Cling Display.cpp / LLVM 23 macro iteration: already patched")
else:
    raise SystemExit(
        "Cling Display.cpp / LLVM 23 macro iteration: expected exactly "
        f"two old loops and typedefs (found loops={old_loop_count}, "
        f"typedefs={old_typedef_count}, new_loops={new_loop_count}); "
        "refusing an unsafe edit"
    )


# CXXRecordDecl::DefinitionData is private in upstream Clang 23.
# DeclUnloader must be a friend because it resets this cache when a
# class definition is rolled back.
declcxx_h = Path("llvm-project/clang/include/clang/AST/DeclCXX.h")
replace_exactly_once(
    declcxx_h,
    "namespace clang {\n\nclass ASTContext;\n",
    "namespace cling { class DeclUnloader; }\n\n"
    "namespace clang {\n\nclass ASTContext;\n",
    "Clang DeclCXX / DeclUnloader forward declaration",
)
replace_exactly_once(
    declcxx_h,
    "  friend class ASTRecordWriter;\n"
    "  friend class ASTWriter;\n"
    "  friend class DeclContext;\n",
    "  friend class ASTRecordWriter;\n"
    "  friend class ASTWriter;\n"
    "  friend class ::cling::DeclUnloader;\n"
    "  friend class DeclContext;\n",
    "Clang DeclCXX / DeclUnloader friendship",
)

# Expose the two CodeGenerator cache-eviction operations expected by
# Cling. Keep access to CodeGenModule's private maps inside that class.
module_builder_h = Path("llvm-project/clang/include/clang/CodeGen/ModuleBuilder.h")
replace_exactly_once(
    module_builder_h,
    "  class Constant;\n  class LLVMContext;\n",
    "  class Constant;\n  class GlobalValue;\n  class LLVMContext;\n",
    "Clang ModuleBuilder / GlobalValue forward declaration",
)
replace_exactly_once(
    module_builder_h,
    "  llvm::Module* StartModule(llvm::StringRef ModuleName, llvm::LLVMContext &C);\n",
    "  llvm::Module* StartModule(llvm::StringRef ModuleName, llvm::LLVMContext &C);\n"
    "  /// Remove the cached constant-string entry for an erased global.\n"
    "  void forgetGlobal(llvm::GlobalValue *GV);\n"
    "  /// Forget deferred emission and mangling state for a symbol.\n"
    "  void forgetDecl(llvm::StringRef MangledName);\n",
    "Clang ModuleBuilder / CodeGenerator compatibility declarations",
)

codegen_module_h = Path("llvm-project/clang/lib/CodeGen/CodeGenModule.h")
replace_exactly_once(
    codegen_module_h,
    "  StringRef getMangledName(GlobalDecl GD);\n",
    "  StringRef getMangledName(GlobalDecl GD);\n"
    "  /// Remove cached code-generation state for a global erased by Cling.\n"
    "  void forgetGlobal(llvm::GlobalValue *GV) {\n"
    "    for (auto I = ConstantStringMap.begin(), E = ConstantStringMap.end();\n"
    "         I != E; ++I) {\n"
    "      if (I->second == GV) {\n"
    "        ConstantStringMap.erase(I);\n"
    "        break;\n"
    "      }\n"
    "    }\n"
    "  }\n"
    "  /// Remove deferred declaration and mangling entries for a symbol.\n"
    "  void forgetDecl(llvm::StringRef MangledName) {\n"
    "    DeferredDecls.erase(MangledName);\n"
    "    Manglings.erase(MangledName);\n"
    "  }\n",
    "Clang CodeGenModule / cache eviction methods",
)

module_builder_cpp = Path("llvm-project/clang/lib/CodeGen/ModuleBuilder.cpp")
replace_exactly_once(
    module_builder_cpp,
    "    llvm::Module *StartModule(llvm::StringRef ModuleName,\n"
    "                              llvm::LLVMContext &C) {\n",
    "    void forgetGlobal(llvm::GlobalValue *GV) {\n"
    "      Builder->forgetGlobal(GV);\n"
    "    }\n"
    "    void forgetDecl(llvm::StringRef MangledName) {\n"
    "      Builder->forgetDecl(MangledName);\n"
    "    }\n"
    "    llvm::Module *StartModule(llvm::StringRef ModuleName,\n"
    "                              llvm::LLVMContext &C) {\n",
    "Clang ModuleBuilder / CodeGeneratorImpl cache eviction",
)
# Locate the public CodeGenerator::StartModule definition by its C++
# signature, not by exact indentation/spacing. LLVM source formatting
# can vary while the declaration itself remains identical.

def insert_before_regex_once(
    path: Path, pattern: str, insertion: str, already: str, label: str
) -> None:
    content = path.read_text(encoding="utf-8")
    if already in content:
        print(f"{label}: already patched")
        return
    matches = list(re.finditer(pattern, content, flags=re.MULTILINE))
    if len(matches) != 1:
        raise SystemExit(
            f"{label}: expected exactly one regex anchor in {path}, found {len(matches)}"
        )
    position = matches[0].start()
    path.write_text(
        content[:position] + insertion + content[position:],
        encoding="utf-8",
    )
    print(f"{label}: patched {path}")

codegenerator_wrappers = (
    "void CodeGenerator::forgetGlobal(llvm::GlobalValue *GV) {\n"
    "  static_cast<CodeGeneratorImpl *>(this)->forgetGlobal(GV);\n"
    "}\n"
    "\n"
    "void CodeGenerator::forgetDecl(llvm::StringRef MangledName) {\n"
    "  static_cast<CodeGeneratorImpl *>(this)->forgetDecl(MangledName);\n"
    "}\n"
    "\n"
)
insert_before_regex_once(
    module_builder_cpp,
    r"^[ \t]*llvm::Module\s*\*\s*CodeGenerator::StartModule\s*"
    r"\(\s*llvm::StringRef\s+ModuleName\s*,\s*"
    r"llvm::LLVMContext\s*&\s*C\s*\)\s*\{",
    codegenerator_wrappers,
    "void CodeGenerator::forgetGlobal(llvm::GlobalValue *GV)",
    "Clang ModuleBuilder / CodeGenerator cache eviction wrappers",
)

# SourceManager::invalidateCache was removed from upstream Clang.
# Restore the API using Clang 23's FileInfos and ContentCache facilities.
source_manager_h = Path("llvm-project/clang/include/clang/Basic/SourceManager.h")
replace_exactly_once(
    source_manager_h,
    "  void clearIDTables();\n",
    "  void clearIDTables();\n"
    "  /// Invalidate the cached contents associated with a source FileID.\n"
    "  void invalidateCache(FileID FID);\n",
    "Clang SourceManager / invalidateCache declaration",
)
source_manager_cpp = Path("llvm-project/clang/lib/Basic/SourceManager.cpp")
replace_exactly_once(
    source_manager_cpp,
    "void SourceManager::initializeForReplay(const SourceManager &Old) {\n",
    "void SourceManager::invalidateCache(FileID FID) {\n"
    "  OptionalFileEntryRef Entry = getFileEntryRefForID(FID);\n"
    "  if (!Entry)\n"
    "    return;\n"
    "\n"
    "  auto FI = FileInfos.find(*Entry);\n"
    "  if (FI != FileInfos.end() && FI->second) {\n"
    "    FI->second->setBuffer(nullptr);\n"
    "    FI->second = nullptr;\n"
    "  }\n"
    "\n"
    "  if (!FID.isInvalid()) {\n"
    "    const SrcMgr::SLocEntry &SLocE = getSLocEntry(FID);\n"
    "    if (SLocE.isFile()) {\n"
    "      SrcMgr::ContentCache &CC =\n"
    "          const_cast<SrcMgr::ContentCache &>(\n"
    "              SLocE.getFile().getContentCache());\n"
    "      CC.setBuffer(nullptr);\n"
    "    }\n"
    "  }\n"
    "}\n"
    "\n"
    "void SourceManager::initializeForReplay(const SourceManager &Old) {\n",
    "Clang SourceManager / invalidateCache implementation",
)

# Restore Preprocessor::removeMacro, which removes a directive from
# the active macro history while retaining its preceding definition.
preprocessor_h = Path("llvm-project/clang/include/clang/Lex/Preprocessor.h")
replace_exactly_once(
    preprocessor_h,
    "  void appendMacroDirective(IdentifierInfo *II, MacroDirective *MD);\n",
    "  void appendMacroDirective(IdentifierInfo *II, MacroDirective *MD);\n"
    "  /// Remove a macro directive from the current macro history.\n"
    "  void removeMacro(IdentifierInfo *II, MacroDirective *MD);\n",
    "Clang Preprocessor / removeMacro declaration",
)
pp_macro_cpp = Path("llvm-project/clang/lib/Lex/PPMacroExpansion.cpp")
replace_exactly_once(
    pp_macro_cpp,
    "void Preprocessor::setLoadedMacroDirective(IdentifierInfo *II,\n",
    "void Preprocessor::removeMacro(IdentifierInfo *II, MacroDirective *MD) {\n"
    "  assert(II && MD);\n"
    "  II->setHasMacroDefinition(false);\n"
    "  CurSubmoduleState->Macros.erase(II);\n"
    "  if (MacroDirective *PrevMD = MD->getPrevious()) {\n"
    "    MacroDirective *PrevPrevMD = PrevMD->getPrevious();\n"
    "    PrevMD->setPrevious(nullptr);\n"
    "    appendMacroDirective(II, PrevMD);\n"
    "    PrevMD->setPrevious(PrevPrevMD);\n"
    "  }\n"
    "}\n"
    "\n"
    "void Preprocessor::setLoadedMacroDirective(IdentifierInfo *II,\n",
    "Clang Preprocessor / removeMacro implementation",
)

# LLVM 23 moved JITLink memory-manager ownership from the object-layer
# callback into LLJITBuilder::setMemoryManagerCreator().
jit_cpp = Path("cling/lib/Interpreter/IncrementalJIT.cpp")
jit_content = jit_cpp.read_text(encoding="utf-8")
if "Builder.setMemoryManagerCreator" in jit_content:
    print("Cling IncrementalJIT / LLVM 23 ORC callbacks: already patched")
else:
    pattern = re.compile(
        r"(?ms)^  // Create ObjectLinkingLayer with our own MemoryManager\.\n"
        r".*?(?=^  Builder\.setCompileFunctionCreator)"
    )
    matches = list(pattern.finditer(jit_content))
    if len(matches) != 1:
        raise SystemExit(
            "Cling IncrementalJIT / LLVM 23 ORC callbacks: "
            f"expected one object-layer factory block, found {len(matches)}"
        )
    replacement = r'''  // LLVM 23 gives LLJIT ownership of the JITLink memory manager.
  // Keep Cling's non-freeing manager, but create it through the new API.
  Builder.setMemoryManagerCreator([&](ExecutionSession &ES)
      -> Expected<std::unique_ptr<jitlink::JITLinkMemoryManager>> {
    if (m_JITLink) {
      unsigned PageSize = cantFail(sys::Process::getPageSize());
      return std::unique_ptr<jitlink::JITLinkMemoryManager>(
          std::make_unique<ClingJITLinkMemoryManager>(PageSize));
    }
    return ES.getExecutorProcessControl().createDefaultMemoryManager();
  });

  // LLVM 23 passes the LLJIT-owned memory manager to this factory.
  Builder.setObjectLinkingLayerCreator(
      [&](ExecutionSession &ES, jitlink::JITLinkMemoryManager &MemMgr)
          -> Expected<std::unique_ptr<ObjectLayer>> {
    if (m_JITLink) {
      return std::unique_ptr<ObjectLayer>(
          std::make_unique<ObjectLinkingLayer>(ES, MemMgr));
    }
    auto MMapper = std::make_unique<ClingMMapper>();
    auto GetMemMgr = [MMapper = std::move(MMapper)](
                         const llvm::MemoryBuffer &) {
      return std::make_unique<ClingMemoryManager>(*MMapper);
    };
    auto Layer =
        std::make_unique<RTDyldObjectLinkingLayer>(ES, std::move(GetMemMgr));
    // Register JIT event listeners if enabled.
    if (cling::utils::ConvertEnvValueToBool(std::getenv("CLING_DEBUG")))
      Layer->registerJITEventListener(
          *JITEventListener::createGDBRegistrationListener());
  #ifdef __linux__
    if (cling::utils::ConvertEnvValueToBool(std::getenv("CLING_PROFILE")))
      Layer->registerJITEventListener(*cling::createPerfJITEventListener());
  #endif

    auto TT = ES.getTargetTriple();
    if (TT.isOSBinFormatCOFF()) {
      Layer->setOverrideObjectFlagsWithResponsibilityFlags(true);
      Layer->setAutoClaimResponsibilityForObjectSymbols(true);
    }
    if (TT.isOSBinFormatELF() &&
        (TT.getArch() == Triple::ArchType::aarch64 ||
         TT.getArch() == Triple::ArchType::ppc64 ||
         TT.getArch() == Triple::ArchType::ppc64le))
      Layer->setAutoClaimResponsibilityForObjectSymbols(true);

    return std::unique_ptr<ObjectLayer>(std::move(Layer));
  });
'''
    start, end = matches[0].span()
    jit_content = jit_content[:start] + replacement + jit_content[end:]
    jit_cpp.write_text(jit_content, encoding="utf-8")
    print("Cling IncrementalJIT / LLVM 23 ORC callbacks: patched")

# Clang 23's DiagnosticConsumer no longer declares finish(). Its source
# lifecycle is represented by BeginSourceFile()/EndSourceFile().
parser_cpp = Path("cling/lib/Interpreter/IncrementalParser.cpp")
parser_content = parser_cpp.read_text(encoding="utf-8")
finish_block = (
    "    void finish() override {\n"
    "      m_PrevClient.finish();\n"
    "      if (auto C = m_Target.getPointer())\n"
    "        C->finish();\n"
    "      SyncDiagCountWithTarget();\n"
    "    }\n"
)
if finish_block in parser_content:
    parser_content = parser_content.replace(finish_block, "", 1)
    parser_cpp.write_text(parser_content, encoding="utf-8")
    print("Cling IncrementalParser / DiagnosticConsumer::finish: patched")
elif "void finish() override" not in parser_content and "m_PrevClient.finish()" not in parser_content:
    print("Cling IncrementalParser / DiagnosticConsumer::finish: already patched")
else:
    raise SystemExit(
        "Cling IncrementalParser / DiagnosticConsumer::finish: "
        "found an unexpected finish() implementation; refusing an unsafe edit"
    )

# Guard against accidentally leaving the obsolete Clang API calls.
if "m_PrevClient.finish()" in parser_content or "C->finish()" in parser_content:
    raise SystemExit("Obsolete DiagnosticConsumer::finish() call remains")

# Final whitespace/error checks for both patched source trees.
run_checked(["git", "-C", str(LLVM_REPO), "diff", "--check"])
run_checked(["git", "-C", str(CLING_REPO), "diff", "--check"])
print("All LLVM 23.1.6 / Cling compatibility patches applied successfully.")
