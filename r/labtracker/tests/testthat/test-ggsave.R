skip_on_os("windows")  # the stand-in `lt` is a POSIX shell script
skip_if_not_installed("ggplot2")

a_plot <- function() {
  ggplot2::ggplot(data.frame(x = 1:3, y = c(2, 1, 3)), ggplot2::aes(x, y)) +
    ggplot2::geom_point()
}

test_that("ggsave() is captured exactly once, not again by its device", {
  fx <- local_autotrack()
  path <- file.path(fx$dir, "gg.png")

  ggplot2::ggsave(path, a_plot(), width = 2, height = 2, dpi = 50)

  calls <- lt_calls(fx$log)
  expect_length(calls, 1L)
  expect_equal(calls[[1]][[3]], path)
  expect_true("figure_r_device=ggsave" %in% metadata_args(calls[[1]]))
})

test_that("ggsave() sends only the numbered pages it wrote", {
  fx <- local_autotrack()
  for (device in list(grDevices::png, NULL)) {
    folder <- if (is.null(device)) "default" else "png"
    dir <- file.path(fx$dir, folder)
    dir.create(dir)
    writeLines("older page", file.path(dir, "page02.png"))
    returned <- ggplot2::ggsave("page%02d.png", a_plot(), device = device, path = dir,
                               width = 2, height = 2, dpi = 50)
    expect_equal(returned, file.path(dir, "page%02d.png"))
    expect_gt(file.size(file.path(dir, "page01.png")), 0)
  }
  paths <- vapply(lt_calls(fx$log), function(args) args[[3]], character(1))
  expect_equal(paths, file.path(fx$dir, c("png", "default"), "page01.png"))
})

test_that("ggsave() keeps its formals, path argument and return value", {
  original <- formals(ggplot2::ggsave)
  fx <- local_autotrack()
  expect_equal(formals(ggplot2::ggsave), original)

  withr::local_dir(fx$dir)
  dir.create("figs")
  returned <- ggplot2::ggsave("sub.pdf", a_plot(), path = "figs", width = 2, height = 2)
  expect_equal(returned, file.path("figs", "sub.pdf"))
  expect_equal(lt_calls(fx$log)[[1]][[3]], file.path(getwd(), "figs", "sub.pdf"))
})

test_that("an svg ggsave is not captured", {
  skip_if_not_installed("svglite")
  fx <- local_autotrack()
  ggplot2::ggsave(file.path(fx$dir, "gg.svg"), a_plot(), width = 2, height = 2)
  expect_length(lt_calls(fx$log), 0L)
})

test_that("a failing ggsave() raises the user's error and captures nothing", {
  fx <- local_autotrack()
  expect_error(ggplot2::ggsave(file.path(fx$dir, "gg.unknownext"), a_plot()))
  expect_length(lt_calls(fx$log), 0L)
  path <- file.path(fx$dir, "retry.png")
  ggplot2::ggsave(path, a_plot(), width = 2, height = 2, dpi = 50)
  calls <- lt_calls(fx$log)
  expect_length(calls, 1L)
  expect_equal(calls[[1]][[3]], path)
})

test_that("the ggsave wrapper survives ggplot2 being unloaded and loaded again", {
  fx <- local_autotrack()
  attached <- "package:ggplot2" %in% search()
  unloaded <- tryCatch({
    unloadNamespace("ggplot2")
    TRUE
  }, error = function(e) FALSE)
  skip_if_not(unloaded, "ggplot2 is in use by another loaded package")
  loadNamespace("ggplot2")
  if (attached) suppressPackageStartupMessages(library(ggplot2))

  ggplot2::ggsave(file.path(fx$dir, "reloaded.png"), a_plot(), width = 2, height = 2, dpi = 50)
  expect_length(lt_calls(fx$log), 1L)
})

test_that("autotrack(FALSE) leaves ggsave working without captures", {
  fx <- local_autotrack()
  lt$autotrack(FALSE)
  path <- file.path(fx$dir, "off.png")
  ggplot2::ggsave(path, a_plot(), width = 2, height = 2, dpi = 50)
  expect_gt(file.size(path), 0)
  expect_length(lt_calls(fx$log), 0L)
})
