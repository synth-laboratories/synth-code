/* The process a panel script runs in: Lua without its io, os and package libraries, and nothing else.
 *
 * It reads one trusted library file, closes itself to everything but its own three pipes, then runs that
 * library over the request on stdin. Files, the network, other processes and the environment are out of
 * reach twice: Lua has no function for them, and the kernel refuses them. When the kernel's part cannot
 * be set up, nothing runs.
 */
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <sys/time.h>
#include <time.h>
#include <unistd.h>

#include "lauxlib.h"
#include "lua.h"
#include "lualib.h"

#if defined(__APPLE__)
#include <sandbox.h>
#elif defined(__linux__)
#include <linux/audit.h>
#include <linux/filter.h>
#include <linux/seccomp.h>
#include <sys/mman.h>
#include <sys/prctl.h>
#include <sys/syscall.h>
#else
#error "The Lua host is built for macOS and Linux"
#endif

/* `python/synth_code/lua_host.py` reads these as `HostExit`. */
enum host_exit {
  EXIT_ANSWERED = 0,
  EXIT_USAGE = 64,
  EXIT_LIBRARY = 65,
  EXIT_NO_SANDBOX = 66,
  EXIT_MEMORY = 67,
  EXIT_TIME = 68,
  EXIT_OUTPUT = 69,
  EXIT_PIPE = 70
};

#define LIBRARY_BYTES_MAX (1024 * 1024)

struct heap {
  size_t used;
  size_t limit;
};

static size_t output_left;

static _Noreturn void stop(enum host_exit code, const char *cause) {
  size_t length = strlen(cause);
  while (length > 0) {
    ssize_t wrote = write(STDERR_FILENO, cause, length);
    if (wrote <= 0) break;
    cause += wrote;
    length -= (size_t)wrote;
  }
  _exit(code);
}

static void out_of_time(int signal_number) {
  (void)signal_number;
  _exit(EXIT_TIME);
}

/* Lua would turn a refusal into an error that a script can catch, so reaching the limit ends the process. */
static void *bounded(void *context, void *block, size_t old_size, size_t new_size) {
  struct heap *heap = context;
  size_t held = block == NULL ? 0 : old_size;
  if (new_size == 0) {
    free(block);
    heap->used -= held;
    return NULL;
  }
  if (new_size > held && new_size - held > heap->limit - heap->used) stop(EXIT_MEMORY, "memory");
  void *moved = realloc(block, new_size);
  if (moved == NULL) stop(EXIT_MEMORY, "memory");
  heap->used = heap->used - held + new_size;
  return moved;
}

static int host_read(lua_State *L) {
  luaL_Buffer request;
  luaL_buffinit(L, &request);
  for (;;) {
    char *into = luaL_prepbuffer(&request);
    ssize_t got = read(STDIN_FILENO, into, LUAL_BUFFERSIZE);
    if (got < 0 && errno == EINTR) continue;
    if (got < 0) stop(EXIT_PIPE, "stdin");
    if (got == 0) break;
    luaL_addsize(&request, (size_t)got);
  }
  luaL_pushresult(&request);
  return 1;
}

static int host_write(lua_State *L) {
  size_t length;
  const char *text = luaL_checklstring(L, 1, &length);
  if (length > output_left) stop(EXIT_OUTPUT, "output");
  output_left -= length;
  while (length > 0) {
    ssize_t wrote = write(STDOUT_FILENO, text, length);
    if (wrote < 0 && errno == EINTR) continue;
    if (wrote <= 0) stop(EXIT_PIPE, "stdout");
    text += wrote;
    length -= (size_t)wrote;
  }
  return 0;
}

static int host_clock(lua_State *L) {
  lua_pushnumber(L, (lua_Number)clock() / (lua_Number)CLOCKS_PER_SEC);
  return 1;
}

#ifdef SYNTH_LUA_PROBE
/* Only in the test build: what a script could try if it escaped Lua. The shipped host has none of this. */
#include <sys/socket.h>
#include <sys/un.h>
static int probe(lua_State *L) {
  static const char *const names[] = {"open", "create", "socket", "fork", "exec", "kill", NULL};
  const char *path = luaL_optstring(L, 2, "/");
  char *argv[] = {(char *)"/bin/ls", NULL};
  char *envp[] = {NULL};
  long result = -1;
  errno = 0;
  switch (luaL_checkoption(L, 1, NULL, names)) {
    case 0: result = open(path, O_RDONLY); break;
    case 1: result = open(path, O_WRONLY | O_CREAT, 0600); break;
    case 2: {
      struct sockaddr_un at = {.sun_family = AF_UNIX};
      strncpy(at.sun_path, path, sizeof at.sun_path - 1);
      result = socket(AF_UNIX, SOCK_STREAM, 0);
      if (result >= 0) result = connect((int)result, (struct sockaddr *)&at, sizeof at);
      break;
    }
    case 3: result = fork(); if (result == 0) _exit(0); break;
    case 4: result = execve(argv[0], argv, envp); break;
    case 5: result = kill(getppid(), 0); break;
  }
  lua_pushinteger(L, result < 0 ? errno : 0);
  return 1;
}
#endif

#if defined(__APPLE__)
/* The header calls this deprecated and names no replacement for a command-line process. */
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wdeprecated-declarations"
static int close_kernel(void) {
  char *cause = NULL;
  if (sandbox_init("(version 1)(deny default)", 0, &cause) == 0) return 1;
  sandbox_free_error(cause);
  return 0;
}
#pragma clang diagnostic pop
#else
#if defined(__x86_64__)
#define HOST_ARCH AUDIT_ARCH_X86_64
#elif defined(__aarch64__)
#define HOST_ARCH AUDIT_ARCH_AARCH64
#else
#error "The Lua host has no system call list for this processor"
#endif
#define LOAD(field) BPF_STMT(BPF_LD | BPF_W | BPF_ABS, offsetof(struct seccomp_data, field))
#define ANSWER(value) BPF_STMT(BPF_RET | BPF_K, (value))
#define ALLOW(name) BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, __NR_##name, 0, 1), ANSWER(SECCOMP_RET_ALLOW)
static int close_kernel(void) {
  struct sock_filter rules[] = {
      LOAD(arch),
      BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, HOST_ARCH, 1, 0),
      ANSWER(SECCOMP_RET_KILL_PROCESS),
      LOAD(nr),
      ALLOW(read), ALLOW(write), ALLOW(brk), ALLOW(munmap), ALLOW(mremap), ALLOW(madvise), ALLOW(futex),
      ALLOW(clock_gettime), ALLOW(getrandom), ALLOW(rt_sigreturn), ALLOW(exit_group),
      /* New memory is never executable. */
      BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, __NR_mmap, 0, 4),
      LOAD(args[2]),
      BPF_JUMP(BPF_JMP | BPF_JSET | BPF_K, PROT_EXEC, 1, 0),
      ANSWER(SECCOMP_RET_ALLOW),
      ANSWER(SECCOMP_RET_KILL_PROCESS),
      ANSWER(SECCOMP_RET_ERRNO | EPERM),
  };
  struct sock_fprog program = {.len = sizeof rules / sizeof rules[0], .filter = rules};
  return prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) == 0 &&
         prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, &program) == 0;
}
#endif

static int no_more_files(void) {
  const struct rlimit none = {0, 0};
  return setrlimit(RLIMIT_CORE, &none) == 0 && setrlimit(RLIMIT_NOFILE, &none) == 0 &&
         setrlimit(RLIMIT_FSIZE, &none) == 0;
}

static int start_clock(long milliseconds) {
  const struct itimerval once = {.it_value = {milliseconds / 1000, (milliseconds % 1000) * 1000}};
  struct sigaction action;
  memset(&action, 0, sizeof action);
  action.sa_handler = out_of_time;
  return sigaction(SIGALRM, &action, NULL) == 0 && setitimer(ITIMER_REAL, &once, NULL) == 0;
}

static long whole(const char *text) {
  char *end = NULL;
  errno = 0;
  long value = strtol(text, &end, 10);
  return errno == 0 && end != text && *end == '\0' && value > 0 ? value : 0;
}

static char *read_library(const char *path, size_t *length) {
  int file = open(path, O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
  char *text = malloc(LIBRARY_BYTES_MAX + 1);
  size_t held = 0;
  if (file < 0 || text == NULL) stop(EXIT_USAGE, "library");
  for (;;) {
    ssize_t got = read(file, text + held, LIBRARY_BYTES_MAX + 1 - held);
    if (got < 0 && errno == EINTR) continue;
    if (got < 0) stop(EXIT_USAGE, "library");
    if (got == 0) break;
    held += (size_t)got;
    if (held > LIBRARY_BYTES_MAX) stop(EXIT_USAGE, "library size");
  }
  close(file);
  *length = held;
  return text;
}

static int host_load_text(lua_State *L) {
  size_t length = 0;
  const char *source = luaL_checklstring(L, 1, &length);
  const char *chunkname = luaL_optstring(L, 2, source);
  const char *mode = luaL_optstring(L, 3, "t");
  if (strcmp(mode, "t") != 0) {
    return luaL_argerror(L, 3, "only text mode 't' is allowed");
  }
  int env = !lua_isnone(L, 4) ? 4 : 0;
  int status = luaL_loadbufferx(L, source, length, chunkname, "t");
  if (status == LUA_OK) {
    if (env != 0) {
      lua_pushvalue(L, env);
      if (!lua_setupvalue(L, -2, 1)) lua_pop(L, 1);
    }
    return 1;
  }
  luaL_pushfail(L);
  lua_insert(L, -2);
  return 2;
}

static int open_libraries(lua_State *L) {
  static const luaL_Reg libraries[] = {
      {LUA_GNAME, luaopen_base},          {LUA_TABLIBNAME, luaopen_table},
      {LUA_STRLIBNAME, luaopen_string},   {LUA_MATHLIBNAME, luaopen_math},
      {LUA_UTF8LIBNAME, luaopen_utf8},    {NULL, NULL}};
  static const char *const reach_outside[] = {"dofile", "loadfile", "print", "warn", NULL};
  /* Only the three debug primitives captured by the trusted sandbox harness before it clears `debug`. */
  static const char *const safe_debug[] = {"sethook", "getinfo", "getmetatable", NULL};
  static const luaL_Reg host[] = {{"read", host_read},   {"write", host_write},
                                  {"clock", host_clock},
#ifdef SYNTH_LUA_PROBE
                                  {"probe", probe},
#endif
                                  {NULL, NULL}};
  for (const luaL_Reg *library = libraries; library->func != NULL; library++) {
    luaL_requiref(L, library->name, library->func, 1);
    lua_pop(L, 1);
  }
  /* Never register full `debug` in LUA_LOADED_TABLE or _G; expose only the minimal hook table. */
  luaopen_debug(L);
  lua_newtable(L);
  for (const char *const *name = safe_debug; *name != NULL; name++) {
    lua_getfield(L, -2, *name);
    lua_setfield(L, -2, *name);
  }
  lua_setglobal(L, LUA_DBLIBNAME);
  lua_pop(L, 1);
  for (const char *const *name = reach_outside; *name != NULL; name++) {
    lua_pushnil(L);
    lua_setglobal(L, *name);
  }
  /* Replace base `load` with a text-only wrapper so binary Lua bytecode can never be loaded. */
  lua_pushcfunction(L, host_load_text);
  lua_setglobal(L, "load");
  luaL_newlib(L, host);
  lua_setglobal(L, "synth_host");
  return 0;
}

/* lua-host MEMORY_BYTES MILLISECONDS OUTPUT_BYTES LIBRARY */
_Noreturn void synth_lua_host(int argc, const char *const *argv) {
  size_t length = 0;
  if (argc != 4) stop(EXIT_USAGE, "usage");
  long memory = whole(argv[0]), milliseconds = whole(argv[1]), output = whole(argv[2]);
  if (memory == 0 || milliseconds == 0 || output == 0) stop(EXIT_USAGE, "limits");
  char *library = read_library(argv[3], &length);
  struct heap heap = {.limit = (size_t)memory};
  output_left = (size_t)output;
  if (!start_clock(milliseconds) || !no_more_files() || !close_kernel()) stop(EXIT_NO_SANDBOX, "sandbox");

  lua_State *L = lua_newstate(bounded, &heap, 0);
  if (L == NULL) stop(EXIT_MEMORY, "memory");
  lua_pushcfunction(L, open_libraries);
  if (lua_pcall(L, 0, 0, 0) != LUA_OK) stop(EXIT_LIBRARY, "libraries");
  if (luaL_loadbufferx(L, library, length, "=library", "t") != LUA_OK || lua_pcall(L, 0, 0, 0) != LUA_OK) {
    const char *cause = lua_tostring(L, -1);
    stop(EXIT_LIBRARY, cause == NULL ? "library" : cause);
  }
  _exit(EXIT_ANSWERED);
}

#ifdef SYNTH_LUA_STANDALONE
int main(int argc, char **argv) { synth_lua_host(argc - 1, (const char *const *)argv + 1); }
#endif
